"""OmexVerifyWorkflow as deployed on main (756eac7), before the save patch.

Only ``run`` differs from the current class: it returns without calling
``save_verification_report`` and never evaluates ``workflow.patched``. Unlike
``RunsVerifyWorkflow``, this workflow starts and awaits child workflows before
it reaches the patch, so its history is a different shape before the marker;
the replay tests prove that shape replays too.

``split_simulator_outcomes`` and ``no_results_error`` are imported rather than
copied: they are pure functions that issue no workflow commands, so they cannot
affect determinism. ``generate_statistics`` comes from the pre-patch Runs copy,
because it does issue a command.

Kept as a copy rather than imported from git so the test does not depend on
history being present in a shallow clone.
"""

import asyncio
import logging
from datetime import timedelta
from typing import Any, Coroutine

from temporalio import workflow
from temporalio.workflow import ChildWorkflowHandle

from biosim_server.biosim_runs import OmexSimWorkflow, OmexSimWorkflowInput, OmexSimWorkflowOutput
from biosim_server.biosim_verify.models import VerifyWorkflowOutput, VerifyWorkflowStatus
from biosim_server.biosim_verify.omex_verify_workflow import (
    OmexVerifyWorkflowInput,
    no_results_error,
    split_simulator_outcomes,
)
from tests.fixtures.retention_history.pre_patch_runs_verify import generate_statistics


@workflow.defn(name="OmexVerifyWorkflow")
class PrePatchOmexVerifyWorkflow:
    """The pre-patch workflow, registered under the same name the client uses."""

    verify_input: OmexVerifyWorkflowInput
    verify_output: VerifyWorkflowOutput

    @workflow.init
    def __init__(self, verify_input: OmexVerifyWorkflowInput) -> None:
        self.verify_input = verify_input
        self.verify_output = VerifyWorkflowOutput(
            workflow_id=workflow.info().workflow_id,
            compare_settings=verify_input.compare_settings,
            workflow_run_id=workflow.info().run_id,
            workflow_status=VerifyWorkflowStatus.IN_PROGRESS,
            timestamp=str(workflow.now()),
            owner_sub=verify_input.owner_sub)

    @workflow.query(name="get_output")
    def get_omex_sim_workflow_output(self) -> VerifyWorkflowOutput:
        return self.verify_output

    @workflow.run
    async def run(self, verify_input: OmexVerifyWorkflowInput) -> VerifyWorkflowOutput:
        workflow.logger.setLevel(level=logging.INFO)
        workflow.logger.info("Main workflow started.")

        child_workflows: list[
            Coroutine[Any, Any, ChildWorkflowHandle[OmexSimWorkflowInput, OmexSimWorkflowOutput]]] = []
        for simulator_spec in verify_input.requested_simulators:
            child_workflows.append(
                workflow.start_child_workflow(OmexSimWorkflow.run,  # type: ignore
                                              args=[OmexSimWorkflowInput(omex_file=verify_input.omex_file,
                                                                         simulator_version=simulator_spec,
                                                                         cache_buster=verify_input.cache_buster)],
                                              result_type=OmexSimWorkflowOutput,
                                              task_queue="verification_tasks", execution_timeout=timedelta(minutes=10), ))

        workflow.logger.info(f"waiting for {len(child_workflows)} child simulation workflows.")
        child_results: list[ChildWorkflowHandle[OmexSimWorkflowInput, OmexSimWorkflowOutput]] = await asyncio.gather(
            *child_workflows)

        outputs: list[OmexSimWorkflowOutput] = []
        for child_result in child_results:
            omex_sim_workflow_output = await child_result
            if not child_result.done():
                raise Exception(
                    "Child workflow did not complete successfully, even after asyncio.gather on all workflows")
            outputs.append(omex_sim_workflow_output)
        simulator_workflow_runs, failures = split_simulator_outcomes(verify_input.requested_simulators, outputs)

        workflow.logger.info("calling activity to generate statistics")
        stats = await generate_statistics(sim_workflow_runs=simulator_workflow_runs,
                                          compare_settings=self.verify_input.compare_settings)

        self.verify_output.workflow_results = stats
        self.verify_output.failed_simulators = failures
        no_results = no_results_error(verify_input.requested_simulators, simulator_workflow_runs, failures)
        if no_results is not None:
            self.verify_output.workflow_status = VerifyWorkflowStatus.FAILED
            self.verify_output.workflow_error = no_results
        else:
            self.verify_output.workflow_status = VerifyWorkflowStatus.COMPLETED
        # The whole point: no save call here, and no patch evaluation.
        return self.verify_output
