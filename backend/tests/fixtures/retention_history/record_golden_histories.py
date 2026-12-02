"""Record the golden histories for the save patch.

A golden history is a real history recorded by the *patched* workflows and
committed as JSON. Replaying it under the current code is what pins the patch:

* it contains the ``save-verification-report-v1`` marker, so renaming
  ``SAVE_REPORT_PATCH_ID`` makes the current code skip a save the history
  scheduled, and replay fails as non-deterministic;
* it contains the scheduled save under its registered name, so renaming the
  activity fails the same way;
* moving the ``save_verification_report`` call within either workflow changes
  the command order, which replay also rejects.

A history recorded at test time cannot do this, because a rename changes the
recording and the replay together. That is why these files are committed and
must not be regenerated to make a failing replay pass: a failure means executions
that already recorded this history would break in production too.

Regenerate only to add a golden for a *new* patch (keep the old files), from
``backend/``::

    uv run python -m tests.fixtures.retention_history.record_golden_histories
"""

import asyncio
import json
import os
from pathlib import Path
from typing import Any

from temporalio import activity
from temporalio.client import Client
from temporalio.common import RetryPolicy
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import UnsandboxedWorkflowRunner, Worker

from biosim_server.biosim_runs import BiosimulatorVersion
from biosim_server.biosim_verify.models import VerifyWorkflowOutput
from biosim_server.biosim_verify.omex_verify_workflow import OmexVerifyWorkflow, OmexVerifyWorkflowInput
from biosim_server.biosim_verify.runs_verify_workflow import RunsVerifyWorkflow, RunsVerifyWorkflowInput
from biosim_server.common.temporal import pydantic_data_converter
from tests.biosim_verify.save_report_helpers import (
    SucceededOmexSimWorkflow,
    archive,
    compare_settings,
    empty_statistics,
    found_run,
)

GOLDEN_DIR = Path(__file__).parent
GOLDEN_RUNS_WORKFLOW_ID = "golden-runs-verify-save-v1"
GOLDEN_OMEX_WORKFLOW_ID = "golden-omex-verify-save-v1"
GOLDEN_RUNS_PATH = GOLDEN_DIR / "runs_verify_save_v1.json"
GOLDEN_OMEX_PATH = GOLDEN_DIR / "omex_verify_save_v1.json"

# The same simulator as the ``simulator_version_copasi`` test fixture, which a
# script cannot request.
_COPASI = BiosimulatorVersion.model_validate_json(
    '{"id":"copasi","name":"COPASI","version":"4.45.296","image_url":"ghcr.io/biosimulators/copasi:4.45.296",'
    '"image_digest":"sha256:7c9cd076eeec494a653353777e42561a2ec9be1bfcc647d0ea84d89fe18999df",'
    '"created":"2024-11-18T15:34:26.233Z","updated":"2024-11-18T15:34:26.233Z"}')


# The client's and worker's identity. The SDK otherwise uses ``<pid>@<hostname>``
# of the recording machine, which lands in every ``identity`` field and in the
# sticky task-queue names, and does not belong in a committed file. Replay never
# reads either. ``_scrub_identity`` is a backstop for any identity set elsewhere.
_IDENTITY = "golden-history-recorder"


@activity.defn(name="save_verification_report_activity")
async def _save(_: VerifyWorkflowOutput) -> bool:
    return True


def _scrub_identity(node: Any) -> Any:
    if isinstance(node, dict):
        return {key: (_IDENTITY if key == "identity" else _scrub_identity(value))
                for key, value in node.items()}
    if isinstance(node, list):
        return [_scrub_identity(item) for item in node]
    return node


async def _record(client: Client) -> None:
    async with Worker(client, task_queue="verification_tasks", identity=_IDENTITY,
                      workflows=[RunsVerifyWorkflow, OmexVerifyWorkflow, SucceededOmexSimWorkflow],
                      activities=[found_run(_COPASI), empty_statistics(), _save],
                      workflow_runner=UnsandboxedWorkflowRunner()):
        await client.execute_workflow(
            RunsVerifyWorkflow.run,
            args=[RunsVerifyWorkflowInput(biosimulations_run_ids=["run1"],
                                          compare_settings=compare_settings())],
            id=GOLDEN_RUNS_WORKFLOW_ID, task_queue="verification_tasks",
            retry_policy=RetryPolicy(maximum_attempts=1))
        await client.execute_workflow(
            OmexVerifyWorkflow.run,
            args=[OmexVerifyWorkflowInput(omex_file=archive(), requested_simulators=[_COPASI],
                                          compare_settings=compare_settings(), cache_buster="0")],
            id=GOLDEN_OMEX_WORKFLOW_ID, task_queue="verification_tasks",
            retry_policy=RetryPolicy(maximum_attempts=1))

    for workflow_id, path in ((GOLDEN_RUNS_WORKFLOW_ID, GOLDEN_RUNS_PATH),
                              (GOLDEN_OMEX_WORKFLOW_ID, GOLDEN_OMEX_PATH)):
        history = await client.get_workflow_handle(workflow_id).fetch_history()
        scrubbed = _scrub_identity(json.loads(history.to_json()))
        path.write_text(json.dumps(scrubbed, indent=2) + "\n")
        print(f"wrote {path} ({len(history.events)} events)")


async def main() -> None:
    env = await WorkflowEnvironment.start_local(
        data_converter=pydantic_data_converter,
        dev_server_existing_path=os.environ.get("TEMPORAL_CLI_PATH"),
        identity=_IDENTITY,
    )
    try:
        await _record(env.client)
    finally:
        await env.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
