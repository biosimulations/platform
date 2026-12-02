import asyncio
from collections.abc import Callable, Sequence
import logging
import random
from typing import Any, Final

from temporalio.worker import Worker, UnsandboxedWorkflowRunner

from biosim_server.biosim_runs import get_existing_biosim_simulation_run_activity, \
    submit_biosim_run_activity, poll_biosim_run_activity, OmexSimWorkflow
from biosim_server.biosim_verify.activities import generate_statistics_activity, save_verification_report_activity
from biosim_server.biosim_verify.omex_verify_workflow import OmexVerifyWorkflow
from biosim_server.biosim_verify.runs_verify_workflow import RunsVerifyWorkflow
from biosim_server.simulations.activities import update_run_status_activity
from biosim_server.simulations.workflow import SimulationRunWorkflow
from biosim_server.dependencies import get_temporal_client, init_standalone

interrupt_event = asyncio.Event()

# Every activity the workflows below schedule. Leaving one out fails nothing at
# startup: the workflow schedules it, no worker can run it, and it retries. The
# report save retries without an attempt limit, so its run would stay open
# forever. tests/biosim_verify/test_report_store_wiring.py pins this list.
WORKER_ACTIVITIES: Final[Sequence[Callable[..., Any]]] = (
    get_existing_biosim_simulation_run_activity,
    submit_biosim_run_activity,
    poll_biosim_run_activity,
    generate_statistics_activity,
    save_verification_report_activity,
    update_run_status_activity,
)


async def main() -> None:
    logging.basicConfig(level=logging.INFO)

    random.seed(667)

    await init_standalone()

    client = get_temporal_client()
    if client is None:
        raise Exception("Could not connect to Temporal service")

    run_futures = []
    handle = Worker(
        client,
        task_queue="verification_tasks",
        workflows=[OmexVerifyWorkflow, OmexSimWorkflow, RunsVerifyWorkflow, SimulationRunWorkflow],
        activities=WORKER_ACTIVITIES,
        workflow_runner=UnsandboxedWorkflowRunner(),
    )
    run_futures.append(handle.run())
    print("Started worker for verification_tasks, ctrl+c to exit")

    await asyncio.gather(*run_futures)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        interrupt_event.set()
        print("\nShutting down workers")
