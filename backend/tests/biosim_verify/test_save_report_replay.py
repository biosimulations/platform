"""Replay of histories recorded before and after the save patch, for both workflows.

The save activity is guarded by ``workflow.patched("save-verification-report-v1")``
in ``RunsVerifyWorkflow`` and ``OmexVerifyWorkflow``. The guard earns its keep only
if every history either workflow can meet replays under the current code, so each
failure mode has its own test:

* a missing guard makes a history recorded *before* the patch non-deterministic
  (``test_pre_patch_history_replays_without_the_save``, and the Omex twin, whose
  history starts and awaits a child workflow before the patch point);
* a changed command order makes a genuinely in-flight execution fail to resume
  (``test_in_flight_workflow_finishes_under_the_new_code``, and the Omex twin);
* a renamed patch ID, a renamed save activity, or a moved save call breaks
  executions that already recorded the patch. Pre-patch histories replay under
  *any* patch ID, so only a history recorded *with* the patch can catch these:
  ``test_golden_history_recorded_with_the_patch_replays`` replays the committed
  golden histories in ``tests/fixtures/retention_history`` (see
  ``record_golden_histories`` there);
* deleting the save call outright would make the pre-patch replays pass for the
  wrong reason, so ``test_patch_guard_is_what_skips_the_save`` pins that the
  current workflow does save.
"""

import asyncio
import json
import uuid
from pathlib import Path

import pytest
from temporalio import activity
from temporalio.client import Client, WorkflowFailureError, WorkflowHistory
from temporalio.common import RetryPolicy
from temporalio.worker import Replayer, UnsandboxedWorkflowRunner, Worker, WorkflowReplayResult

from biosim_server.biosim_runs import BiosimSimulationRunStatus, BiosimulatorVersion
from biosim_server.biosim_runs.activities import GetExistingBiosimSimulationRunActivityInput, \
    GetExistingBiosimSimulationRunActivityOutput
from biosim_server.biosim_verify.activities import GenerateStatisticsActivityInput, SAVE_REPORT_ACTIVITY_NAME
from biosim_server.biosim_verify.models import GenerateStatisticsActivityOutput, VerifyWorkflowOutput, \
    VerifyWorkflowStatus
from biosim_server.biosim_verify.omex_verify_workflow import OmexVerifyWorkflow, OmexVerifyWorkflowInput
from biosim_server.biosim_verify.runs_verify_workflow import RunsVerifyWorkflow, SAVE_REPORT_PATCH_ID
from biosim_server.common.temporal import pydantic_data_converter
from tests.biosim_verify.save_report_helpers import (
    SucceededOmexSimWorkflow,
    archive,
    compare_settings,
    empty_statistics,
    found_run,
    workflow_run,
)
from tests.fixtures.retention_history.pre_patch_omex_verify import PrePatchOmexVerifyWorkflow
from tests.fixtures.retention_history.pre_patch_runs_verify import (
    PrePatchRunsVerifyWorkflow,
    PrePatchRunsVerifyWorkflowInput,
)
from tests.fixtures.retention_history.record_golden_histories import (
    GOLDEN_OMEX_PATH,
    GOLDEN_OMEX_WORKFLOW_ID,
    GOLDEN_RUNS_PATH,
    GOLDEN_RUNS_WORKFLOW_ID,
)


def _replayer() -> Replayer:
    """A Replayer configured the way the workers are.

    ``workflow_runner`` is what validation and replay both use; the sandboxed
    default cannot import this module on Python 3.13.
    """
    return Replayer(
        workflows=[RunsVerifyWorkflow, OmexVerifyWorkflow],
        data_converter=pydantic_data_converter,
        workflow_runner=UnsandboxedWorkflowRunner(),
    )


def _assert_replayed_to_completion(result: WorkflowReplayResult) -> None:
    """Replay succeeded *and* reached the recorded execution's completion.

    Asserting the completion event is what distinguishes "replayed and finished"
    from "replayed only as far as the recorded history went".
    """
    assert result.replay_failure is None
    assert result.history is not None
    completed = [event for event in result.history.events
                 if event.HasField("workflow_execution_completed_event_attributes")]
    assert len(completed) == 1


def _omex_input(simulator_version: BiosimulatorVersion) -> OmexVerifyWorkflowInput:
    # One simulator, so the history has a real child-workflow start and result
    # before the patch point -- the shape that differs from RunsVerifyWorkflow.
    return OmexVerifyWorkflowInput(omex_file=archive(), requested_simulators=[simulator_version],
                                   compare_settings=compare_settings(), cache_buster="0")


async def _record_pre_patch_history(
    client: Client, simulator_version: BiosimulatorVersion,
) -> tuple[str, VerifyWorkflowOutput]:
    """Run the pre-patch workflow to completion and return its id and result."""
    async with Worker(client, task_queue="verification_tasks",
                      workflows=[PrePatchRunsVerifyWorkflow],
                      activities=[found_run(simulator_version), empty_statistics()],
                      workflow_runner=UnsandboxedWorkflowRunner()):
        workflow_id = f"pre-patch-{uuid.uuid4()}"
        result: VerifyWorkflowOutput = await client.execute_workflow(
            PrePatchRunsVerifyWorkflow.run,
            args=[PrePatchRunsVerifyWorkflowInput(biosimulations_run_ids=["run1"],
                                                  compare_settings=compare_settings())],
            id=workflow_id, task_queue="verification_tasks",
            retry_policy=RetryPolicy(maximum_attempts=1))
    return workflow_id, result


@pytest.mark.asyncio
async def test_pre_patch_history_replays_without_the_save(
    temporal_client: Client, simulator_version_copasi: BiosimulatorVersion,
) -> None:
    """A history recorded before the patch replays under the current workflow.

    The recorded history has no patch marker, so ``workflow.patched`` returns
    False on replay and the save activity is never scheduled. If the guard were
    missing, replay would raise a nondeterminism error instead of completing.
    (A renamed patch ID would *not* fail here -- a history with no marker
    replays the same under any ID. The golden-history test covers that.)
    """
    workflow_id, recorded = await _record_pre_patch_history(temporal_client, simulator_version_copasi)
    assert recorded.workflow_status == VerifyWorkflowStatus.COMPLETED

    history = await temporal_client.get_workflow_handle(workflow_id).fetch_history()

    # raise_on_replay_failure defaults to True, so a nondeterminism error fails here.
    _assert_replayed_to_completion(await _replayer().replay_workflow(history))


@pytest.mark.asyncio
async def test_in_flight_workflow_finishes_under_the_new_code(
    temporal_client: Client, simulator_version_copasi: BiosimulatorVersion,
) -> None:
    """A workflow that started on the old code finishes on the new code.

    This is the deployment case, and it is not what the replay test above covers:
    there the whole history was recorded pre-patch, so replay only has to agree
    with itself. Here the execution is genuinely mid-flight -- started by a worker
    running the pre-patch class and stopped while blocked inside its run-fetch
    activity -- and then resumed by a worker running the *current* class.

    Two things must hold, and they are different in kind:

    * the current code must replay the commands the old code recorded without a
      nondeterminism error, which is what makes the deploy safe for executions
      already in progress;
    * the resumed execution *does* save its report. ``workflow.patched`` returns
      True when the workflow is not replaying -- a resumed execution is running
      new commands for the first time -- so an in-flight verification is caught
      up rather than left unsaved. That is the desired behaviour, and it is why
      no worker drain is needed for this change.
    """
    started = asyncio.Event()
    release = asyncio.Event()
    saved: list[VerifyWorkflowOutput] = []

    @activity.defn(name="get_existing_biosim_simulation_run_activity")
    async def blocking_fetch(
        arg: GetExistingBiosimSimulationRunActivityInput,
    ) -> GetExistingBiosimSimulationRunActivityOutput:
        started.set()
        await release.wait()
        return GetExistingBiosimSimulationRunActivityOutput(
            status=BiosimSimulationRunStatus.SUCCEEDED,
            biosim_workflow_run=workflow_run(arg.biosim_run_id, simulator_version_copasi))

    @activity.defn(name="save_verification_report_activity")
    async def save(output: VerifyWorkflowOutput) -> bool:
        saved.append(output)
        return True

    workflow_id = f"in-flight-{uuid.uuid4()}"

    # Phase 1: the pre-patch code starts the execution and blocks inside its
    # run-fetch activity, so the history stops mid-execution.
    async with Worker(temporal_client, task_queue="verification_tasks",
                      workflows=[PrePatchRunsVerifyWorkflow],
                      activities=[blocking_fetch, empty_statistics()],
                      workflow_runner=UnsandboxedWorkflowRunner()):
        handle = await temporal_client.start_workflow(
            PrePatchRunsVerifyWorkflow.run,
            args=[PrePatchRunsVerifyWorkflowInput(biosimulations_run_ids=["run1"],
                                                  compare_settings=compare_settings())],
            id=workflow_id, task_queue="verification_tasks",
            retry_policy=RetryPolicy(maximum_attempts=1))
        await asyncio.wait_for(started.wait(), timeout=30)

    # Phase 2: that worker is gone, so the current code resumes the execution.
    # A nondeterminism error surfaces here as a workflow failure or a hang, so the
    # timeout is part of the assertion: the resumed execution must finish.
    release.set()
    async with Worker(temporal_client, task_queue="verification_tasks",
                      workflows=[RunsVerifyWorkflow],
                      activities=[blocking_fetch, empty_statistics(), save],
                      workflow_runner=UnsandboxedWorkflowRunner()):
        try:
            result = await asyncio.wait_for(handle.result(), timeout=20)
        except (asyncio.TimeoutError, WorkflowFailureError) as error:
            raise AssertionError(
                "The current code could not resume the pre-patch execution: a recorded "
                "command no longer matches, so replay is non-deterministic."
            ) from error

    assert result.workflow_status == VerifyWorkflowStatus.COMPLETED
    # The resumed execution ran the save for the first time, so the report is
    # caught up rather than lost -- the reason this change needs no worker drain.
    assert len(saved) == 1
    assert saved[0].workflow_status == VerifyWorkflowStatus.COMPLETED


@pytest.mark.asyncio
async def test_patch_guard_is_what_skips_the_save(
    temporal_client: Client, simulator_version_copasi: BiosimulatorVersion,
) -> None:
    """The current workflow *does* save, so the skip above is the guard's doing.

    Without this, the replay test would pass just as well if the save call had
    been deleted outright.
    """
    saved: list[VerifyWorkflowOutput] = []

    @activity.defn(name="save_verification_report_activity")
    async def save(output: VerifyWorkflowOutput) -> bool:
        saved.append(output)
        return True

    async with Worker(temporal_client, task_queue="verification_tasks",
                      workflows=[RunsVerifyWorkflow],
                      activities=[found_run(simulator_version_copasi), empty_statistics(), save],
                      workflow_runner=UnsandboxedWorkflowRunner()):
        await temporal_client.execute_workflow(
            RunsVerifyWorkflow.run,
            args=[PrePatchRunsVerifyWorkflowInput(biosimulations_run_ids=["run1"],
                                                  compare_settings=compare_settings())],
            id=f"post-patch-{uuid.uuid4()}", task_queue="verification_tasks",
            retry_policy=RetryPolicy(maximum_attempts=1))

    assert len(saved) == 1


@pytest.mark.asyncio
async def test_pre_patch_omex_history_replays_without_the_save(
    temporal_client: Client, simulator_version_copasi: BiosimulatorVersion,
) -> None:
    """The Omex twin of the pre-patch replay, over a history with a child workflow.

    ``OmexVerifyWorkflow`` reaches the patch point only after starting and
    awaiting one child workflow per simulator, so its history differs from the
    Runs one everywhere before the marker. This puts "no drain needed" on the same
    footing for both patched workflows.
    """
    workflow_id = f"pre-patch-omex-{uuid.uuid4()}"
    async with Worker(temporal_client, task_queue="verification_tasks",
                      workflows=[PrePatchOmexVerifyWorkflow, SucceededOmexSimWorkflow],
                      activities=[empty_statistics()],
                      workflow_runner=UnsandboxedWorkflowRunner()):
        recorded: VerifyWorkflowOutput = await temporal_client.execute_workflow(
            PrePatchOmexVerifyWorkflow.run, args=[_omex_input(simulator_version_copasi)],
            id=workflow_id, task_queue="verification_tasks",
            retry_policy=RetryPolicy(maximum_attempts=1))
    assert recorded.workflow_status == VerifyWorkflowStatus.COMPLETED

    history = await temporal_client.get_workflow_handle(workflow_id).fetch_history()
    # The child really ran, so the replayed history has the shape this test is for.
    assert any(event.HasField("start_child_workflow_execution_initiated_event_attributes")
               for event in history.events)

    _assert_replayed_to_completion(await _replayer().replay_workflow(history))


@pytest.mark.asyncio
async def test_in_flight_omex_workflow_finishes_under_the_new_code(
    temporal_client: Client, simulator_version_copasi: BiosimulatorVersion,
) -> None:
    """An Omex verification started on the old code finishes, and saves, on the new code.

    The execution is stopped inside its statistics activity -- after its child
    workflow has finished, just before the patch point -- and resumed by a worker
    running the current class. As in the Runs case, replay must accept what the
    old code recorded, and the resumed execution runs the save for the first time.
    """
    started = asyncio.Event()
    release = asyncio.Event()
    saved: list[VerifyWorkflowOutput] = []

    @activity.defn(name="generate_statistics_activity")
    async def blocking_statistics(_: GenerateStatisticsActivityInput) -> GenerateStatisticsActivityOutput:
        started.set()
        await release.wait()
        return GenerateStatisticsActivityOutput(sims_run_info=[], comparison_statistics={})

    @activity.defn(name="save_verification_report_activity")
    async def save(output: VerifyWorkflowOutput) -> bool:
        saved.append(output)
        return True

    workflow_id = f"in-flight-omex-{uuid.uuid4()}"

    # Phase 1: the pre-patch code runs the child and blocks inside statistics.
    async with Worker(temporal_client, task_queue="verification_tasks",
                      workflows=[PrePatchOmexVerifyWorkflow, SucceededOmexSimWorkflow],
                      activities=[blocking_statistics],
                      workflow_runner=UnsandboxedWorkflowRunner()):
        handle = await temporal_client.start_workflow(
            PrePatchOmexVerifyWorkflow.run, args=[_omex_input(simulator_version_copasi)],
            id=workflow_id, task_queue="verification_tasks",
            retry_policy=RetryPolicy(maximum_attempts=1))
        await asyncio.wait_for(started.wait(), timeout=30)

    # Phase 2: the current code resumes it. The timeout is part of the assertion.
    release.set()
    async with Worker(temporal_client, task_queue="verification_tasks",
                      workflows=[OmexVerifyWorkflow, SucceededOmexSimWorkflow],
                      activities=[blocking_statistics, save],
                      workflow_runner=UnsandboxedWorkflowRunner()):
        try:
            result = await asyncio.wait_for(handle.result(), timeout=20)
        except (asyncio.TimeoutError, WorkflowFailureError) as error:
            raise AssertionError(
                "The current code could not resume the pre-patch Omex execution: a recorded "
                "command no longer matches, so replay is non-deterministic."
            ) from error

    assert result.workflow_status == VerifyWorkflowStatus.COMPLETED
    assert len(saved) == 1
    assert saved[0].workflow_status == VerifyWorkflowStatus.COMPLETED


def _golden(workflow_id: str, path: Path) -> WorkflowHistory:
    return WorkflowHistory.from_json(workflow_id, path.read_text())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "workflow_id, path",
    [(GOLDEN_RUNS_WORKFLOW_ID, GOLDEN_RUNS_PATH), (GOLDEN_OMEX_WORKFLOW_ID, GOLDEN_OMEX_PATH)],
    ids=["runs", "omex"],
)
async def test_golden_history_recorded_with_the_patch_replays(workflow_id: str, path: Path) -> None:
    """A history that already recorded the patch replays under the current code.

    This is the case the pre-patch tests cannot see. The golden history was
    recorded by the patched workflow and committed, so it carries the patch
    marker and the scheduled save as they were on the day the patch shipped --
    exactly what a deployed execution has. Renaming ``SAVE_REPORT_PATCH_ID`` or the
    save activity, or moving the save call, makes the current code disagree with
    it, and replay fails as non-deterministic. The first two are also asserted
    directly so the failure names its cause.

    If this fails, do not re-record the golden to make it pass: executions that
    recorded the same history in production would fail the same way.
    """
    history = _golden(workflow_id, path)

    recorded_patch_ids = [
        json.loads(event.marker_recorded_event_attributes.details["patch-data"].payloads[0].data)["id"]
        for event in history.events
        if event.HasField("marker_recorded_event_attributes")
        and event.marker_recorded_event_attributes.marker_name == "core_patch"
    ]
    assert recorded_patch_ids == [SAVE_REPORT_PATCH_ID], (
        "SAVE_REPORT_PATCH_ID no longer matches the marker deployed histories carry"
    )
    recorded_activities = [
        event.activity_task_scheduled_event_attributes.activity_type.name
        for event in history.events if event.HasField("activity_task_scheduled_event_attributes")
    ]
    assert SAVE_REPORT_ACTIVITY_NAME in recorded_activities, (
        "SAVE_REPORT_ACTIVITY_NAME no longer matches the activity deployed histories scheduled"
    )

    _assert_replayed_to_completion(await _replayer().replay_workflow(history))
