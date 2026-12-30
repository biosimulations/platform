"""Standalone lifecycle: every global service handle must be cleared on shutdown.

A handle left set after shutdown points at a closed Motor client, so a restart
or the next test in the same process picks up a dead service.
"""

import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from biosim_server import dependencies
from biosim_server.api import main as api_main
from biosim_server.config import get_settings
from biosim_server.dependencies import shutdown_standalone
from biosim_server.simulators import router as simulators_router

_REGISTRY_LIST = Path(__file__).parents[1] / "simulators" / "fixtures" / "simulators_latest.json"


def _install_stub_services() -> tuple[AsyncMock, AsyncMock]:
    """Populate every global handle with a mock service; return the two owned ones."""
    db_service = AsyncMock()
    file_service = AsyncMock()
    dependencies.set_database_service(db_service)
    dependencies.set_omex_database_service(AsyncMock())
    dependencies.set_simulation_run_database_service(AsyncMock())
    dependencies.set_project_database_service(AsyncMock())
    dependencies.set_verification_database_service(AsyncMock())
    dependencies.set_verification_report_store(AsyncMock())
    dependencies.set_file_service(file_service)
    dependencies.set_biosim_service(AsyncMock())
    dependencies.set_temporal_client(AsyncMock())
    dependencies.set_mongo_client(AsyncMock())
    dependencies.set_http_client(AsyncMock())
    return db_service, file_service


@pytest.mark.asyncio
async def test_shutdown_standalone_clears_every_service_handle() -> None:
    _install_stub_services()

    await shutdown_standalone()

    # The OMEX handle used to be the one omission: get_omex_database_service()
    # kept returning a service bound to the Motor client closed below.
    assert dependencies.get_omex_database_service() is None
    assert dependencies.get_database_service() is None
    assert dependencies.get_simulation_run_database_service() is None
    assert dependencies.get_project_database_service() is None
    assert dependencies.get_verification_database_service() is None
    assert dependencies.get_verification_report_store() is None
    assert dependencies.get_file_service() is None
    assert dependencies.get_biosim_service() is None
    assert dependencies.get_temporal_client() is None
    assert dependencies.get_mongo_client() is None
    # get_http_client() lazily re-creates a client, so check the global itself.
    assert dependencies.global_http_client is None


@pytest.mark.asyncio
async def test_shutdown_standalone_closes_shared_services() -> None:
    """The db/file services that own the shared client are closed, not just unset."""
    db_service, file_service = _install_stub_services()

    await shutdown_standalone()

    db_service.close.assert_awaited_once()
    file_service.close.assert_awaited_once()


def _run_app_once() -> list[str]:
    """Start the app, read two simulator routes, shut it down; return the upstream paths fetched."""
    fetched: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        fetched.append(request.url.path)
        return httpx.Response(200, json=json.loads(_REGISTRY_LIST.read_text(encoding="utf-8")))

    registry_client = httpx.AsyncClient(
        base_url="https://biosimulators.test", transport=httpx.MockTransport(upstream)
    )
    # Entering and leaving TestClient runs the app's lifespan.
    with TestClient(api_main.app) as client:
        dependencies.set_biosimulators_http_client(registry_client)
        assert client.get("/simulators/latest").status_code == 200
        assert client.get("/simulators/copasi").status_code == 200
    assert registry_client.is_closed
    return fetched


def test_a_restarted_app_reads_the_registry_through_its_new_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The simulators service must not outlive the registry client it was built on.

    The fetched paths matter, not just the 200s: a service left over from the
    first run still answers the list from its cache.
    """
    # Shutdown closes every handle it finds, so hide the ones other tests left;
    # monkeypatch puts them back.
    for name in list(vars(dependencies)):
        if name.startswith("global_"):
            monkeypatch.setattr(dependencies, name, None)
    monkeypatch.setattr(simulators_router, "_simulators_service", None)
    # Startup needs Mongo, Temporal and Auth0, and none of them is under test.
    monkeypatch.setattr(api_main, "init_standalone", AsyncMock())
    monkeypatch.setattr(api_main, "warm_discovery_cache", AsyncMock())
    monkeypatch.setattr(get_settings().auth0, "required", False)

    assert _run_app_once() == ["/simulators/latest", "/simulators/copasi"]
    assert _run_app_once() == ["/simulators/latest", "/simulators/copasi"]
