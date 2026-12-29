"""BiosimulatorsService: validation policy, status mapping, header isolation, cache wiring."""

import asyncio
import json
import logging
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import HTTPException

from biosim_server.common.upstream import _PUBLIC_FETCH_HEADERS
from biosim_server.simulators.cache import (
    CACHE_FRESH_SECONDS,
    NOT_FOUND_SECONDS,
    SimulatorResourceCache,
    SimulatorsCache,
)
from biosim_server.simulators.models import OntologyNamespace, SimulatorList
from biosim_server.simulators.service import CACHEABLE_KEYS, BiosimulatorsService

FIXTURES = Path(__file__).parent / "fixtures"
BASE_URL = "https://api.biosimulators.test"

Handler = Callable[[httpx.Request], httpx.Response]


def _load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _client(handler: Handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=BASE_URL, transport=httpx.MockTransport(handler))


def _registry_handler(seen: list[str], known: set[str] | None = None) -> Handler:
    """Version lists (arrays) and details, recording each path and query; IDs not ``known`` are 404."""

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.raw_path.decode())
        segments = request.url.path.strip("/").split("/")
        if known is not None and segments[1] not in known:
            return httpx.Response(404)
        detail = _load("simulator_detail.json")
        return httpx.Response(200, json=[detail] if len(segments) == 2 else detail)

    return handler


def _skipped(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.getMessage().startswith("Skipped an invalid")]


@pytest.mark.asyncio
async def test_list_is_cached_within_the_fresh_window() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=_load("simulators_latest.json"))

    async with _client(handler) as client:
        service = BiosimulatorsService(client)
        first = await service.get_simulators_latest()
        second = await service.get_simulators_latest()

    assert isinstance(first, SimulatorList)
    assert first == second
    assert calls == 1


@pytest.mark.asyncio
async def test_ontology_terms_are_trimmed_and_cached_per_namespace() -> None:
    calls: list[str] = []
    ontologies = _load("ontology_terms.json")

    def handler(request: httpx.Request) -> httpx.Response:
        namespace = request.url.path.rsplit("/", 1)[-1]
        calls.append(namespace)
        return httpx.Response(200, json=ontologies[namespace])

    async with _client(handler) as client:
        service = BiosimulatorsService(client)
        first = await service.get_ontology(OntologyNamespace.EDAM)
        second = await service.get_ontology(OntologyNamespace.EDAM)
        other = await service.get_ontology(OntologyNamespace.SBO)

    assert first == second
    assert [(term.id, term.name) for term in first.terms] == [(t["id"], t["name"]) for t in ontologies["EDAM"]]
    assert [term.id for term in other.terms] == [t["id"] for t in ontologies["SBO"]]
    assert calls == ["EDAM", "SBO"]


@pytest.mark.asyncio
async def test_detail_and_version_lists_are_cached_for_the_fresh_window() -> None:
    seen: list[str] = []
    now = [0.0]

    async with _client(_registry_handler(seen)) as client:
        service = BiosimulatorsService(client, resources=SimulatorResourceCache(clock=lambda: now[0]))
        for _ in range(3):
            versions = await service.get_simulator_versions("copasi")
            await service.get_simulator_version("copasi", "latest", include_tests=True)
        assert seen == ["/simulators/copasi", "/simulators/copasi/latest?includeTests=true"]

        now[0] = CACHE_FRESH_SECONDS
        await service.get_simulator_versions("copasi")

    assert seen[2:] == ["/simulators/copasi"]  # expired, so fetched again
    assert versions.simulator_id == "copasi"
    assert versions.model_dump(by_alias=True)["simulatorId"] == "copasi"


@pytest.mark.asyncio
async def test_every_spelling_of_an_id_shares_one_cache_entry_and_one_fetch() -> None:
    """The registry ignores case in IDs, so `VCell` must not buy a second 1.2 MB fetch."""
    seen: list[str] = []
    async with _client(_registry_handler(seen)) as client:
        service = BiosimulatorsService(client)
        for spelling in ("copasi", "COPASI", "Copasi"):
            assert (await service.get_simulator_versions(spelling)).simulator_id == "copasi"
            await service.get_simulator_version(spelling, "latest", include_tests=False)

    assert seen == ["/simulators/copasi", "/simulators/copasi/latest"]


@pytest.mark.asyncio
async def test_an_upstream_404_is_remembered_only_briefly() -> None:
    seen: list[str] = []
    registered = False
    now = [0.0]

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json=[_load("simulator_detail.json")]) if registered else httpx.Response(404)

    async with _client(handler) as client:
        service = BiosimulatorsService(client, resources=SimulatorResourceCache(clock=lambda: now[0]))
        for _ in range(3):
            with pytest.raises(HTTPException) as raised:
                await service.get_simulator_versions("new-simulator")
            assert raised.value.status_code == 404
        assert len(seen) == 1

        registered = True
        now[0] = NOT_FOUND_SECONDS
        assert (await service.get_simulator_versions("new-simulator")).versions
    assert len(seen) == 2


@pytest.mark.asyncio
async def test_a_flood_of_unknown_ids_does_not_evict_a_known_simulator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("biosim_server.simulators.cache.RESOURCE_MAX_ENTRIES", 2)
    monkeypatch.setattr("biosim_server.simulators.cache.NOT_FOUND_MAX_ENTRIES", 2)
    seen: list[str] = []
    async with _client(_registry_handler(seen, known={"copasi"})) as client:
        service = BiosimulatorsService(client)
        await service.get_simulator_versions("copasi")
        for number in range(10):
            with pytest.raises(HTTPException):
                await service.get_simulator_versions(f"made-up-{number}")
        await service.get_simulator_versions("copasi")

    assert seen.count("/simulators/copasi") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [500, 429])
async def test_only_a_404_is_remembered_other_failures_are_retried(failure: int) -> None:
    statuses = [failure, 200]

    def handler(request: httpx.Request) -> httpx.Response:
        status = statuses.pop(0)
        return httpx.Response(status, json=[_load("simulator_detail.json")] if status == 200 else None)

    async with _client(handler) as client:
        service = BiosimulatorsService(client)
        with pytest.raises(HTTPException) as raised:
            await service.get_simulator_versions("copasi")
        assert raised.value.status_code == 502
        assert (await service.get_simulator_versions("copasi")).versions


class _GatedRegistry:
    """An upstream that holds every request until released, and records the peak in flight."""

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.in_flight = 0
        self.peak = 0
        self.seen: list[str] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request.url.path)
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        try:
            await self.release.wait()
        finally:
            self.in_flight -= 1
        name = "simulators_latest.json" if request.url.path == "/simulators/latest" else "simulator_detail.json"
        body = _load(name)
        return httpx.Response(200, json=body if isinstance(body, list) else [body])


async def _let_tasks_run() -> None:
    for _ in range(50):
        await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_concurrent_callers_of_one_simulator_share_one_fetch() -> None:
    registry = _GatedRegistry()
    async with httpx.AsyncClient(base_url=BASE_URL, transport=httpx.MockTransport(registry)) as client:
        service = BiosimulatorsService(client)
        callers = [asyncio.create_task(service.get_simulator_versions("copasi")) for _ in range(8)]
        await _let_tasks_run()
        registry.release.set()
        results = await asyncio.gather(*callers)

    assert len(registry.seen) == 1
    assert all(result == results[0] for result in results)


@pytest.mark.asyncio
async def test_fetches_for_different_ids_are_capped_and_never_delay_the_registry_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "biosim_server.simulators.service.get_settings",
        lambda: SimpleNamespace(simulators_upstream_max_concurrent=3),
    )
    registry = _GatedRegistry()
    async with httpx.AsyncClient(base_url=BASE_URL, transport=httpx.MockTransport(registry)) as client:
        service = BiosimulatorsService(client)
        callers = [asyncio.create_task(service.get_simulator_versions(f"sim-{n}")) for n in range(10)]
        await _let_tasks_run()
        assert registry.peak == len(registry.seen) == 3

        # Every slot is taken, and the fixed-key list still goes straight upstream
        latest = asyncio.create_task(service.get_simulators_latest())
        await _let_tasks_run()
        assert "/simulators/latest" in registry.seen

        registry.release.set()
        await asyncio.gather(*callers, latest)

    assert len(registry.seen) == 11  # the queued fetches all ran in the end


@pytest.mark.asyncio
async def test_waiting_for_a_slot_counts_against_the_fetch_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("biosim_server.simulators.service.UPSTREAM_FETCH_BUDGET_SECONDS", 0.05)
    monkeypatch.setattr(
        "biosim_server.simulators.service.get_settings",
        lambda: SimpleNamespace(simulators_upstream_max_concurrent=1),
    )
    async with httpx.AsyncClient(base_url=BASE_URL, transport=httpx.MockTransport(_hanging)) as client:
        service = BiosimulatorsService(client)
        results = await asyncio.wait_for(
            asyncio.gather(*(service.get_simulator_versions(f"sim-{n}") for n in range(3)), return_exceptions=True),
            timeout=2.0,
        )

    assert [getattr(result, "status_code", None) for result in results] == [504, 504, 504]


@pytest.mark.asyncio
async def test_detail_forwards_include_tests_upstream_and_nothing_else() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json=_load("simulator_detail.json"))

    async with _client(handler) as client:
        service = BiosimulatorsService(client)
        detail = await service.get_simulator_version("copasi", "7.7.0", include_tests=True)
        await service.get_simulator_version("copasi", "7.7.0", include_tests=False)

    assert seen == [
        f"{BASE_URL}/simulators/copasi/7.7.0?includeTests=true",
        f"{BASE_URL}/simulators/copasi/7.7.0",
    ]
    # The fixture's validation tests survive the round trip when they were requested.
    assert detail.biosimulators is not None
    assert detail.biosimulators.validation_tests is not None
    assert len(detail.biosimulators.validation_tests.results or []) == 3


@pytest.mark.asyncio
async def test_upstream_sees_exactly_the_public_fetch_headers() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(request.headers)
        return httpx.Response(200, json=_load("simulators_latest.json"))

    client = httpx.AsyncClient(
        base_url=BASE_URL,
        transport=httpx.MockTransport(handler),
        headers={"Authorization": "Bearer caller-token", "Cookie": "session=1", "Origin": "https://frontend.test"},
    )
    async with client:
        service = BiosimulatorsService(client)
        await service.get_simulators_latest()

    assert seen == {**_PUBLIC_FETCH_HEADERS, "host": "api.biosimulators.test"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("upstream_status", "expected_status"),
    # Any upstream 4xx but 404 is our contract breaking, never the caller's error:
    # these routes promise 404/429/502/504 and never a 401.
    [(404, 404), (400, 502), (401, 502), (403, 502), (418, 502), (429, 502), (500, 502)],
)
async def test_upstream_status_mapping(upstream_status: int, expected_status: int) -> None:
    async with _client(lambda request: httpx.Response(upstream_status, json={"detail": "x"})) as client:
        service = BiosimulatorsService(client)
        with pytest.raises(HTTPException) as raised:
            await service.get_simulators_latest()

    assert raised.value.status_code == expected_status
    assert "x" not in str(raised.value.detail)


@pytest.mark.asyncio
async def test_upstream_timeout_maps_to_504() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow upstream")

    async with _client(handler) as client:
        service = BiosimulatorsService(client)
        with pytest.raises(HTTPException) as raised:
            await service.get_simulators_latest()

    assert raised.value.status_code == 504


@pytest.mark.asyncio
async def test_upstream_transport_failure_maps_to_502() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    async with _client(handler) as client:
        service = BiosimulatorsService(client)
        with pytest.raises(HTTPException) as raised:
            await service.get_simulators_latest()

    assert raised.value.status_code == 502


async def _hanging(request: httpx.Request) -> httpx.Response:
    """An upstream that neither answers nor fails, like a slow-drip body the
    per-phase httpx timeout never ends."""
    await asyncio.sleep(3600)
    raise AssertionError("unreachable")


@pytest.mark.asyncio
async def test_a_fetch_past_the_budget_maps_to_504(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("biosim_server.simulators.service.UPSTREAM_FETCH_BUDGET_SECONDS", 0.05)
    async with httpx.AsyncClient(base_url=BASE_URL, transport=httpx.MockTransport(_hanging)) as client:
        service = BiosimulatorsService(client)
        with caplog.at_level(logging.WARNING, logger="biosim_server.simulators.service"):
            with pytest.raises(HTTPException) as raised:
                await asyncio.wait_for(service.get_simulator_version("vcell", "latest", False), timeout=2.0)

    assert raised.value.status_code == 504
    assert any(getattr(record, "upstream_outcome", None) == "timeout" for record in caplog.records)


@pytest.mark.asyncio
async def test_a_hanging_refresh_still_serves_the_last_good_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stale list answers while the refresh hangs, and the budget ends the refresh."""
    monkeypatch.setattr("biosim_server.simulators.service.UPSTREAM_FETCH_BUDGET_SECONDS", 0.2)
    now = [0.0]
    good_body = _load("simulators_latest.json")
    hang = [False]

    async def handler(request: httpx.Request) -> httpx.Response:
        if hang[0]:
            return await _hanging(request)
        return httpx.Response(200, json=good_body)

    async with httpx.AsyncClient(base_url=BASE_URL, transport=httpx.MockTransport(handler)) as client:
        cache = SimulatorsCache(CACHEABLE_KEYS, clock=lambda: now[0], stale_wait_seconds=0.05)
        service = BiosimulatorsService(client, cache)
        good = await service.get_simulators_latest()
        now[0] = CACHE_FRESH_SECONDS + 1
        hang[0] = True
        served = await asyncio.wait_for(service.get_simulators_latest(), timeout=1.0)
        assert served == good
        # Let the budget end the hung refresh: it fails, so the stale value stands.
        await asyncio.sleep(0.3)
        assert await asyncio.wait_for(service.get_simulators_latest(), timeout=1.0) == good


@pytest.mark.asyncio
async def test_oversize_body_maps_to_502(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "biosim_server.common.upstream.get_settings",
        lambda: SimpleNamespace(upstream_max_response_bytes=64),
    )
    async with _client(lambda request: httpx.Response(200, json=_load("simulators_latest.json"))) as client:
        service = BiosimulatorsService(client)
        with pytest.raises(HTTPException) as raised:
            await service.get_simulators_latest()

    assert raised.value.status_code == 502


@pytest.mark.asyncio
async def test_malformed_list_entry_is_skipped_with_a_warning_naming_id_and_version(
    caplog: pytest.LogCaptureFixture,
) -> None:
    entries = _load("simulators_latest.json")
    broken = {"id": "broken", "name": "Broken", "version": "9.9", "algorithms": "not-a-list"}

    async with _client(lambda request: httpx.Response(200, json=[*entries, broken])) as client:
        service = BiosimulatorsService(client)
        with caplog.at_level(logging.WARNING):
            result = await service.get_simulators_latest()

    assert [spec.id for spec in result.simulators] == [entry["id"] for entry in entries]
    skipped = _skipped(caplog)
    assert len(skipped) == 1
    assert "broken" in skipped[0].getMessage() and "9.9" in skipped[0].getMessage()
    assert getattr(skipped[0], "upstream_outcome", None) == "entry_skipped"


@pytest.mark.asyncio
async def test_list_where_every_entry_is_invalid_maps_to_502() -> None:
    """A non-empty upstream list with zero valid entries is an invalid body, not a blank page."""
    broken = {"id": "broken", "name": "Broken", "version": "9.9", "algorithms": "not-a-list"}

    async with _client(lambda request: httpx.Response(200, json=[broken])) as client:
        service = BiosimulatorsService(client)
        with pytest.raises(HTTPException) as raised:
            await service.get_simulators_latest()

    assert raised.value.status_code == 502


@pytest.mark.asyncio
async def test_an_empty_registry_list_is_an_invalid_body(caplog: pytest.LogCaptureFixture) -> None:
    """The registry is never legitimately empty, so `[]` is a 502, not a blank page cached as fresh."""
    async with _client(lambda request: httpx.Response(200, json=[])) as client:
        service = BiosimulatorsService(client)
        with caplog.at_level(logging.WARNING), pytest.raises(HTTPException) as raised:
            await service.get_simulators_latest()

    assert raised.value.status_code == 502
    assert any(getattr(record, "upstream_outcome", None) == "invalid_body" for record in caplog.records)


@pytest.mark.asyncio
async def test_an_empty_registry_list_keeps_serving_the_last_good_list() -> None:
    now = [0.0]
    bodies: list[Any] = [_load("simulators_latest.json"), []]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=bodies.pop(0))

    async with _client(handler) as client:
        service = BiosimulatorsService(client, SimulatorsCache(CACHEABLE_KEYS, clock=lambda: now[0]))
        good = await service.get_simulators_latest()
        now[0] = CACHE_FRESH_SECONDS + 1  # expired, so the next call refreshes and gets `[]`
        served = await service.get_simulators_latest()

    assert bodies == []  # the refresh really did fetch the empty body
    assert served == good
    assert served.simulators


@pytest.mark.asyncio
async def test_an_empty_version_list_is_still_a_valid_envelope() -> None:
    """Only the registry list rejects `[]`; the per-simulator list accepts it."""
    async with _client(lambda request: httpx.Response(200, json=[])) as client:
        service = BiosimulatorsService(client)
        result = await service.get_simulator_versions("copasi")

    assert result.versions == []


@pytest.mark.asyncio
async def test_invalid_detail_maps_to_502_and_logs_the_outcome(caplog: pytest.LogCaptureFixture) -> None:
    async with _client(
        lambda request: httpx.Response(200, json={"id": "copasi", "name": "COPASI", "algorithms": "not-a-list"})
    ) as client:
        service = BiosimulatorsService(client)
        with caplog.at_level(logging.WARNING), pytest.raises(HTTPException) as raised:
            await service.get_simulator_version("copasi", "latest", include_tests=False)

    assert raised.value.status_code == 502
    assert any(getattr(record, "upstream_outcome", None) == "invalid_body" for record in caplog.records)


@pytest.mark.asyncio
async def test_non_list_detail_and_versions_bodies_map_to_502() -> None:
    async with _client(lambda request: httpx.Response(200, json=["unexpected"])) as client:
        service = BiosimulatorsService(client)
        with pytest.raises(HTTPException) as detail_error:
            await service.get_simulator_version("copasi", "latest", include_tests=False)
        with pytest.raises(HTTPException) as versions_error:
            await service.get_simulator_versions("copasi")

    assert detail_error.value.status_code == 502
    assert versions_error.value.status_code == 502


@pytest.mark.asyncio
async def test_cache_rejects_keys_outside_the_five_declared() -> None:
    async def loader() -> SimulatorList:
        raise AssertionError("a non-declared key must be rejected before any loader runs")

    cache = SimulatorsCache(CACHEABLE_KEYS)
    with pytest.raises(ValueError):
        await cache.get("simulators/copasi", loader)


def test_exactly_five_keys_are_declared() -> None:
    assert CACHEABLE_KEYS == frozenset(
        {
            "simulators/latest",
            "ontologies/EDAM",
            "ontologies/SBO",
            "ontologies/KISAO",
            "ontologies/SPDX",
        }
    )
