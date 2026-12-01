"""The workflow half of report saving: where it is called and what a failure means.

Each test runs a real workflow against stubbed activities, so the assertions are
about the workflow's own behaviour rather than about MongoDB: the report is
offered at every finished exit point, a failed save is swallowed, and a
cancellation is not.
"""

import asyncio
import uuid
from datetime import timedelta
from typing import Any

import pytest
from temporalio import activity
from temporalio.client import Client, WorkflowFailureError
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError, is_cancelled_exception
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from biosim_server.biosim_omex import OmexFile
from biosim_server.biosim_runs import BiosimSimulationRunStatus, BiosimulatorVersion
from biosim_server.biosim_runs.activities import GetExistingBiosimSimulationRunActivityInput, \
    GetExistingBiosimSimulationRunActivityOutput
from biosim_server.biosim_verify.activities import save_verification_report_activity
from biosim_server.biosim_verify.models import VerifyWorkflowOutput, VerifyWorkflowStatus
from biosim_server.biosim_verify.omex_verify_workflow import OmexVerifyWorkflow, OmexVerifyWorkflowInput
from biosim_server.biosim_verify.report_store import VerificationReportStore
from biosim_server.biosim_verify import runs_verify_workflow
from biosim_server.biosim_verify.runs_verify_workflow import RunsVerifyWorkflow, RunsVerifyWorkflowInput
from tests.biosim_verify.save_report_helpers import (
    compare_settings,
    empty_statistics,
    found_run,
)


async def _execute_runs_workflow(client: Client, activities: list[Any],
                                 run_ids: list[str]) -> VerifyWorkflowOutput:
    async with Worker(client, task_queue="verification_tasks", workflows=[RunsVerifyWorkflow],
                      activities=activities, workflow_runner=UnsandboxedWorkflowRunner()):
        result: VerifyWorkflowOutput = await client.execute_workflow(
            RunsVerifyWorkflow.run,
            args=[RunsVerifyWorkflowInput(biosimulations_run_ids=run_ids,
                                          compare_settings=compare_settings())],
            id=f"save-report-{uuid.uuid4()}", task_queue="verification_tasks",
            retry_policy=RetryPolicy(maximum_attempts=1))
    return result


@pytest.mark.asyncio
async def test_not_found_exit_point_saves_the_report(temporal_client: Client) -> None:
    """The early ``return`` after a missing run still persists its report."""
    saved: list[VerifyWorkflowOutput] = []

    @activity.defn(name="get_existing_biosim_simulation_run_activity")
    async def not_found(_: GetExistingBiosimSimulationRunActivityInput) -> GetExistingBiosimSimulationRunActivityOutput:
        return GetExistingBiosimSimulationRunActivityOutput(status=BiosimSimulationRunStatus.RUN_ID_NOT_FOUND)

    @activity.defn(name="save_verification_report_activity")
    async def save(output: VerifyWorkflowOutput) -> bool:
        saved.append(output)
        return True

    result = await _execute_runs_workflow(temporal_client, [not_found, save], ["missing"])

    assert result.workflow_status == VerifyWorkflowStatus.RUN_ID_NOT_FOUND
    assert [output.workflow_status for output in saved] == [VerifyWorkflowStatus.RUN_ID_NOT_FOUND]
    assert saved[0].workflow_error == "Simulation run with id missing not found."


@pytest.mark.asyncio
async def test_completed_exit_point_saves_the_report(temporal_client: Client,
                                                     simulator_version_copasi: BiosimulatorVersion) -> None:
    """The successful ``return`` at the end of the run persists its report."""
    saved: list[VerifyWorkflowOutput] = []

    @activity.defn(name="save_verification_report_activity")
    async def save(output: VerifyWorkflowOutput) -> bool:
        saved.append(output)
        return True

    result = await _execute_runs_workflow(
        temporal_client, [found_run(simulator_version_copasi), empty_statistics(), save], ["run1"])

    assert result.workflow_status == VerifyWorkflowStatus.COMPLETED
    assert len(saved) == 1
    assert saved[0].workflow_id == result.workflow_id
    assert saved[0].workflow_status == VerifyWorkflowStatus.COMPLETED


@pytest.mark.asyncio
async def test_omex_exit_point_saves_the_report(temporal_client: Client) -> None:
    """``OmexVerifyWorkflow`` has one finished exit point and saves there too."""
    saved: list[VerifyWorkflowOutput] = []

    @activity.defn(name="save_verification_report_activity")
    async def save(output: VerifyWorkflowOutput) -> bool:
        saved.append(output)
        return True

    archive = OmexFile(file_hash_md5="hash", uploaded_filename="m.omex", bucket_name="test",
                       omex_gcs_path="m.omex", file_size=1)
    async with Worker(temporal_client, task_queue="verification_tasks", workflows=[OmexVerifyWorkflow],
                      activities=[empty_statistics(), save],
                      workflow_runner=UnsandboxedWorkflowRunner()):
        result: VerifyWorkflowOutput = await temporal_client.execute_workflow(
            OmexVerifyWorkflow.run,
            # No requested simulators: the workflow still reaches its single
            # finished exit point, without starting child simulation workflows.
            args=[OmexVerifyWorkflowInput(omex_file=archive, requested_simulators=[],
                                          compare_settings=compare_settings(), cache_buster="0")],
            id=f"save-report-{uuid.uuid4()}", task_queue="verification_tasks",
            retry_policy=RetryPolicy(maximum_attempts=1))

    assert result.workflow_status == VerifyWorkflowStatus.COMPLETED
    assert len(saved) == 1
    assert saved[0].workflow_id == result.workflow_id


@pytest.mark.asyncio
async def test_failed_save_does_not_fail_the_verification(temporal_client: Client,
                                                          simulator_version_copasi: BiosimulatorVersion) -> None:
    """A storage outage leaves the verification COMPLETED; the save is best-effort."""
    attempts = 0

    @activity.defn(name="save_verification_report_activity")
    async def save(_: VerifyWorkflowOutput) -> bool:
        nonlocal attempts
        attempts += 1
        raise ApplicationError("storage down", non_retryable=True)

    result = await _execute_runs_workflow(
        temporal_client, [found_run(simulator_version_copasi), empty_statistics(), save], ["run1"])

    assert result.workflow_status == VerifyWorkflowStatus.COMPLETED
    # non_retryable means exactly one attempt, not five
    assert attempts == 1


@pytest.mark.asyncio
async def test_transient_save_failure_is_retried(temporal_client: Client,
                                                 simulator_version_copasi: BiosimulatorVersion) -> None:
    """A retryable failure is retried under the activity's retry policy."""
    attempts = 0

    @activity.defn(name="save_verification_report_activity")
    async def save(_: VerifyWorkflowOutput) -> bool:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient database error")
        return True

    result = await _execute_runs_workflow(
        temporal_client, [found_run(simulator_version_copasi), empty_statistics(), save], ["run1"])

    assert result.workflow_status == VerifyWorkflowStatus.COMPLETED
    assert attempts == 2


@pytest.mark.asyncio
async def test_cancellation_during_save_cancels_the_workflow(temporal_client: Client,
                                                             simulator_version_copasi: BiosimulatorVersion) -> None:
    """Cancellation is re-raised, so a cancelled workflow does not return a result."""
    started = asyncio.Event()

    @activity.defn(name="save_verification_report_activity")
    async def save(_: VerifyWorkflowOutput) -> bool:
        started.set()
        await asyncio.Event().wait()  # block until the activity is cancelled
        return True

    async with Worker(temporal_client, task_queue="verification_tasks", workflows=[RunsVerifyWorkflow],
                      activities=[found_run(simulator_version_copasi), empty_statistics(), save],
                      workflow_runner=UnsandboxedWorkflowRunner()):
        handle = await temporal_client.start_workflow(
            RunsVerifyWorkflow.run,
            args=[RunsVerifyWorkflowInput(biosimulations_run_ids=["run1"],
                                          compare_settings=compare_settings())],
            id=f"save-report-{uuid.uuid4()}", task_queue="verification_tasks",
            retry_policy=RetryPolicy(maximum_attempts=1))
        await asyncio.wait_for(started.wait(), timeout=30)
        await handle.cancel()
        with pytest.raises(WorkflowFailureError) as excinfo:
            await asyncio.wait_for(handle.result(), timeout=30)

    assert is_cancelled_exception(excinfo.value.cause)


@pytest.mark.integration_local
@pytest.mark.asyncio
async def test_real_activity_stores_the_finished_report(
        temporal_client: Client, verification_report_store_mongo: VerificationReportStore,
        simulator_version_copasi: BiosimulatorVersion) -> None:
    """The real activity, store and workflow together: the report is readable back."""
    result = await _execute_runs_workflow(
        temporal_client,
        [found_run(simulator_version_copasi), empty_statistics(), save_verification_report_activity],
        ["run1"])

    assert result.workflow_status == VerifyWorkflowStatus.COMPLETED
    assert await verification_report_store_mongo.get(result.workflow_id) == result

@pytest.mark.asyncio
async def test_save_is_scheduled_with_the_intended_timeout_and_retry_policy(
    temporal_client: Client, simulator_version_copasi: BiosimulatorVersion,
) -> None:
    """Pin the options the save activity is actually scheduled with, read from history.

    The values are written out here rather than imported, so changing a constant
    fails this test. Each one carries a decision:

    * one minute per attempt is what ends a stuck write, because Motor sets no
      socket timeout;
    * ``maximum_attempts=0`` (unlimited) keeps a storage outage from closing the
      workflow with no stored report;
    * the 30 s ceiling is the retry cadence the monitoring advice assumes.
    """
    @activity.defn(name="save_verification_report_activity")
    async def save(_: VerifyWorkflowOutput) -> bool:
        return True

    workflow_id = f"save-report-options-{uuid.uuid4()}"
    async with Worker(temporal_client, task_queue="verification_tasks", workflows=[RunsVerifyWorkflow],
                      activities=[found_run(simulator_version_copasi), empty_statistics(), save],
                      workflow_runner=UnsandboxedWorkflowRunner()):
        await temporal_client.execute_workflow(
            RunsVerifyWorkflow.run,
            args=[RunsVerifyWorkflowInput(biosimulations_run_ids=["run1"],
                                          compare_settings=compare_settings())],
            id=workflow_id, task_queue="verification_tasks",
            retry_policy=RetryPolicy(maximum_attempts=1))

    history = await temporal_client.get_workflow_handle(workflow_id).fetch_history()
    scheduled = [
        event.activity_task_scheduled_event_attributes for event in history.events
        if event.HasField("activity_task_scheduled_event_attributes")
        and event.activity_task_scheduled_event_attributes.activity_type.name
        == "save_verification_report_activity"
    ]
    assert len(scheduled) == 1
    attrs = scheduled[0]
    assert attrs.start_to_close_timeout.ToTimedelta() == timedelta(minutes=1)
    assert attrs.retry_policy.maximum_attempts == 0
    assert attrs.retry_policy.initial_interval.ToTimedelta() == timedelta(seconds=2)
    assert attrs.retry_policy.backoff_coefficient == 2.0
    assert attrs.retry_policy.maximum_interval.ToTimedelta() == timedelta(seconds=30)


@pytest.mark.asyncio
async def test_save_succeeds_after_more_than_five_failures(
    temporal_client: Client, simulator_version_copasi: BiosimulatorVersion,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A save that fails more than five times still succeeds: no attempt cap.

    The old policy gave up after five attempts, which closed the workflow and
    started the retention clock with no stored report -- turning a storage outage
    longer than a few minutes into permanent loss.
    """
    # Shorten only the intervals. The attempt limit is taken from the real policy,
    # so this test fails if a cap is reintroduced.
    real_policy = runs_verify_workflow.SAVE_REPORT_RETRY_POLICY
    assert real_policy.maximum_attempts == 0, "the save retry policy must be uncapped"
    monkeypatch.setattr(
        runs_verify_workflow, "SAVE_REPORT_RETRY_POLICY",
        RetryPolicy(initial_interval=timedelta(milliseconds=10),
                    backoff_coefficient=1.0, maximum_interval=timedelta(milliseconds=10),
                    maximum_attempts=real_policy.maximum_attempts),
    )
    attempts = 0

    @activity.defn(name="save_verification_report_activity")
    async def save(_: VerifyWorkflowOutput) -> bool:
        nonlocal attempts
        attempts += 1
        if attempts <= 7:
            raise RuntimeError("transient database error")
        return True

    result = await _execute_runs_workflow(
        temporal_client, [found_run(simulator_version_copasi), empty_statistics(), save], ["run1"])

    assert result.workflow_status == VerifyWorkflowStatus.COMPLETED
    assert attempts == 8
