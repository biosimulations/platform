"""The report store's start-up wiring.

Three lines connect the store to the running services. Removing any one of them
left the rest of the suite green while verifications quietly stopped being
durable:

- ``init_standalone`` calls ``VerificationReportStore.ensure_indexes()``. The
  unique ``workflow_id`` index is what makes the store write-once; without it,
  two concurrent saves can both insert.
- ``init_standalone`` calls ``set_verification_report_store(...)``. Without it,
  GET always misses the store, and the save activity takes its "no store
  configured" branch, which logs and returns, so every verification completes
  unsaved.
- The worker registers ``save_verification_report_activity``. Without it, the
  save retries without an attempt limit and the run never closes.

The other store tests get their store from a fixture that does the first two
steps itself, so none of them notices if production stops doing them.
"""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo.errors import DuplicateKeyError
from testcontainers.mongodb import MongoDbContainer  # type: ignore

from biosim_server import dependencies
from biosim_server.biosim_verify.activities import save_verification_report_activity
from biosim_server.common.storage import FileServiceLocal
from biosim_server.config import get_settings
from biosim_server.worker.worker_main import WORKER_ACTIVITIES

# A database no fixture touches, dropped before and after. A unique index left
# behind by another test's fixture would make a missing ensure_indexes() pass.
_WIRING_DATABASE = "report_store_wiring"


@pytest.fixture
def _restore_dependency_globals(monkeypatch: pytest.MonkeyPatch) -> None:
    # init_standalone and shutdown_standalone replace every process-wide service
    # handle. Recording each one through monkeypatch puts the previous value
    # back at teardown, so later tests start from the state they would have.
    for name in list(vars(dependencies)):
        if name.startswith("global_"):
            monkeypatch.setattr(dependencies, name, getattr(dependencies, name))


@pytest.mark.asyncio
@pytest.mark.usefixtures("_restore_dependency_globals")
async def test_init_standalone_installs_the_report_store_with_its_unique_index(
    mongodb_container: MongoDbContainer,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    mongodb_uri = mongodb_container.get_connection_url()
    settings = get_settings()
    monkeypatch.setattr(settings, "mongodb_uri", mongodb_uri)
    monkeypatch.setattr(settings, "mongodb_database", _WIRING_DATABASE)
    # init_standalone connects to Temporal before it reaches Mongo, and builds
    # the configured file service; neither is under test here.
    temporal_client_class = MagicMock()
    temporal_client_class.connect = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr(dependencies, "TemporalClient", temporal_client_class)
    monkeypatch.setattr(
        dependencies, "_make_file_service", lambda _backend: FileServiceLocal(base_dir=tmp_path)
    )
    dependencies.set_verification_report_store(None)

    client: AsyncIOMotorClient = AsyncIOMotorClient(mongodb_uri)
    await client.drop_database(_WIRING_DATABASE)
    try:
        await dependencies.init_standalone()
        try:
            assert dependencies.get_verification_report_store() is not None
            # Insert directly: save() checks for an existing row first, so a
            # second save() returns False with or without the index.
            reports = client[_WIRING_DATABASE][settings.mongodb_collection_verify_reports]
            await reports.insert_one({"workflow_id": "wiring-test"})
            with pytest.raises(DuplicateKeyError):
                await reports.insert_one({"workflow_id": "wiring-test"})
        finally:
            await dependencies.shutdown_standalone()
    finally:
        await client.drop_database(_WIRING_DATABASE)
        client.close()


def test_the_worker_registers_the_report_save_activity() -> None:
    assert save_verification_report_activity in WORKER_ACTIVITIES
