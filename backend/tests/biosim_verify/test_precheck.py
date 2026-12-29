"""The shared precheck loader's time budget and cancellation, and the shape check's cost.

The router tests cover the decision matrix; these pin how ``load_run_inputs``
behaves when fetches are slow, raise, or outlive their caller:

* each fetch is its own task, so a fetch that finished keeps its result when
  another is cut off by ``PRECHECK_TIME_BUDGET_SECONDS``;
* the budget and a cancelled caller both cancel every unfinished fetch before
  ``load_run_inputs`` gives control back, so no fetch outlives the request;
* every fetch the budget cuts off is logged, on the submission path too;
* only finished runs are remembered between calls, and only a fixed number of
  fetches run at once.
"""

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from biosim_server.biosim_runs.models import HDF5Dataset, HDF5File, HDF5Group
from biosim_server.biosim_verify import precheck
from biosim_server.biosim_verify.models import MAX_VERIFY_RUN_IDS
from biosim_server.biosim_verify.precheck import (
    RunInputs,
    _Outcome,
    _UpstreamRunRecord,
    assess_runs,
    load_run_inputs,
)
from biosim_server.config import Settings
from tests.api.test_precheck_router import DEFAULT_DATASET, _metadata, _run_record

SHORT_BUDGET_SECONDS = 0.2
# Far above the short budget: a test that reaches it means the budget did not fire.
NO_HANG_SECONDS = 5.0


class _Upstreams:
    """Stub run-record and metadata upstreams whose fetches can hang until cancelled."""

    def __init__(self, *, hang_records: set[str] | None = None, hang_metadata: set[str] | None = None) -> None:
        self.hang_records = hang_records or set()
        self.hang_metadata = hang_metadata or set()
        self.entered: list[str] = []
        self.cancelled: list[str] = []

    async def _hang(self, label: str) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled.append(label)
            raise

    async def runs(self, request: httpx.Request) -> httpx.Response:
        run_id = request.url.path.split("/")[2]
        self.entered.append(f"record {run_id}")
        if run_id in self.hang_records:
            await self._hang(f"record {run_id}")
        return httpx.Response(200, json=_run_record())

    async def simdata(self, request: httpx.Request) -> httpx.Response:
        run_id = request.url.path.split("/")[2]
        self.entered.append(f"metadata {run_id}")
        if run_id in self.hang_metadata:
            await self._hang(f"metadata {run_id}")
        return httpx.Response(200, json=_metadata(run_id, DEFAULT_DATASET))


@pytest.fixture
def install(monkeypatch: pytest.MonkeyPatch) -> Callable[..., Any]:
    def _install(upstreams: Any, *, budget: float | None = None) -> Any:
        monkeypatch.setattr(
            precheck,
            "get_http_client",
            lambda: httpx.AsyncClient(base_url="https://runs.test", transport=httpx.MockTransport(upstreams.runs)),
        )
        monkeypatch.setattr(
            precheck,
            "get_simdata_http_client",
            lambda: httpx.AsyncClient(base_url="https://simdata.test", transport=httpx.MockTransport(upstreams.simdata)),
        )
        monkeypatch.setattr(precheck, "get_database_service", lambda: None)
        if budget is not None:
            monkeypatch.setattr(precheck, "PRECHECK_TIME_BUDGET_SECONDS", budget)
        return upstreams

    return _install


def _budget_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING and "time budget" in record.getMessage()
    ]


@pytest.mark.asyncio
async def test_metadata_cut_off_by_the_budget_keeps_the_loaded_record(
    install: Callable[..., _Upstreams], caplog: pytest.LogCaptureFixture
) -> None:
    """Both records load at once and both metadata fetches hang: the runs stay
    eligible with a metadata warning instead of losing their records."""
    upstreams = install(_Upstreams(hang_metadata={"r1", "r2"}), budget=SHORT_BUDGET_SECONDS)

    with caplog.at_level(logging.WARNING):
        inputs = await asyncio.wait_for(load_run_inputs(["r1", "r2"]), NO_HANG_SECONDS)
    result = assess_runs(["r1", "r2"], inputs)

    for run_id in ("r1", "r2"):
        assert inputs[run_id].record_outcome == _Outcome.OK
        assert inputs[run_id].metadata_outcome == _Outcome.UNAVAILABLE
    assert [run.eligible for run in result.runs] == [True, True]
    assert [run.run_status for run in result.runs] == ["SUCCEEDED", "SUCCEEDED"]
    assert result.eligible is True
    assert [warning.model_dump() for warning in result.warnings] == [
        {"code": "metadata_unavailable", "run_ids": ["r1", "r2"], "dataset": None}
    ]
    # Both hanging fetches were cancelled before load_run_inputs returned
    assert sorted(upstreams.cancelled) == ["metadata r1", "metadata r2"]
    assert _budget_warnings(caplog) == [
        "The run-precheck time budget of 0.2 s ran out and its unfinished fetches were cancelled. "
        "Run records not loaded: none. Metadata not loaded: r1, r2."
    ]


@pytest.mark.asyncio
async def test_a_record_cut_off_by_the_budget_excludes_the_run_and_keeps_its_metadata(
    install: Callable[..., _Upstreams], caplog: pytest.LogCaptureFixture
) -> None:
    upstreams = install(_Upstreams(hang_records={"r2"}), budget=SHORT_BUDGET_SECONDS)

    with caplog.at_level(logging.WARNING):
        inputs = await asyncio.wait_for(load_run_inputs(["r1", "r2"]), NO_HANG_SECONDS)
    result = assess_runs(["r1", "r2"], inputs)

    assert inputs["r2"].record_outcome == _Outcome.UNAVAILABLE
    assert inputs["r2"].metadata_outcome == _Outcome.OK
    assert inputs["r2"].hdf5_file is not None
    by_id = {run.run_id: run for run in result.runs}
    assert by_id["r1"].eligible is True
    assert by_id["r2"].exclusion == "upstream_unavailable"
    assert upstreams.cancelled == ["record r2"]
    assert _budget_warnings(caplog) == [
        "The run-precheck time budget of 0.2 s ran out and its unfinished fetches were cancelled. "
        "Run records not loaded: r2. Metadata not loaded: none."
    ]


@pytest.mark.asyncio
async def test_the_budget_bounds_the_whole_load_when_every_fetch_hangs(install: Callable[..., _Upstreams]) -> None:
    upstreams = install(_Upstreams(hang_records={"r1", "r2"}, hang_metadata={"r1", "r2"}), budget=SHORT_BUDGET_SECONDS)

    inputs = await asyncio.wait_for(load_run_inputs(["r1", "r2"]), NO_HANG_SECONDS)

    for run_id in ("r1", "r2"):
        assert inputs[run_id].record_outcome == _Outcome.UNAVAILABLE
        assert inputs[run_id].metadata_outcome == _Outcome.UNAVAILABLE
    assert sorted(upstreams.cancelled) == ["metadata r1", "metadata r2", "record r1", "record r2"]


@pytest.mark.asyncio
async def test_the_submission_path_logs_the_runs_the_budget_cut_off(
    install: Callable[..., _Upstreams], caplog: pytest.LogCaptureFixture
) -> None:
    """POST /verify/runs skips a run whose metadata is missing, so the log line is
    the only trace that its overlap check was skipped."""
    upstreams = install(_Upstreams(hang_metadata={"r2"}), budget=SHORT_BUDGET_SECONDS)

    with caplog.at_level(logging.WARNING):
        inputs = await asyncio.wait_for(load_run_inputs(["r1", "r2"], include_run_records=False), NO_HANG_SECONDS)

    assert inputs["r1"].hdf5_file is not None
    assert inputs["r2"].hdf5_file is None
    assert inputs["r2"].record_outcome is None  # the submission path requests no run records
    assert not any(label.startswith("record") for label in upstreams.entered)
    assert _budget_warnings(caplog) == [
        "The run-precheck time budget of 0.2 s ran out and its unfinished fetches were cancelled. "
        "Run records not loaded: none. Metadata not loaded: r2."
    ]


@pytest.mark.asyncio
async def test_a_cancelled_caller_cancels_every_fetch_before_returning(install: Callable[..., _Upstreams]) -> None:
    """A client disconnect must not leave upstream fetches running until their own timeouts."""
    upstreams = install(_Upstreams(hang_records={"r1", "r2"}, hang_metadata={"r1", "r2"}))  # default 40 s budget
    caller = asyncio.create_task(load_run_inputs(["r1", "r2"]))
    async with asyncio.timeout(NO_HANG_SECONDS):
        while len(upstreams.entered) < 4:
            await asyncio.sleep(0.01)

    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller

    assert sorted(upstreams.cancelled) == ["metadata r1", "metadata r2", "record r1", "record r2"]


@pytest.mark.asyncio
async def test_one_fetch_raising_unexpectedly_does_not_void_the_others(
    install: Callable[..., _Upstreams], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A task group cancels every sibling when one child raises; the loader must not let one."""
    install(_Upstreams())
    real_load_run_metadata = precheck._load_run_metadata

    async def broken_for_r2(run_id: str, db_service: Any) -> Any:
        if run_id == "r2":
            raise RuntimeError("a bug in one fetch")
        return await real_load_run_metadata(run_id, db_service)

    monkeypatch.setattr(precheck, "_load_run_metadata", broken_for_r2)

    with caplog.at_level(logging.ERROR):
        inputs = await asyncio.wait_for(load_run_inputs(["r1", "r2"]), NO_HANG_SECONDS)

    assert inputs["r1"].metadata_outcome == _Outcome.OK
    assert inputs["r2"].metadata_outcome == _Outcome.UNAVAILABLE
    assert inputs["r1"].record_outcome == inputs["r2"].record_outcome == _Outcome.OK
    assert any(
        record.levelno == logging.ERROR and record.getMessage() == "The precheck metadata fetch raised for r2"
        for record in caplog.records
    )


class _Runs:
    """Upstreams with a settable run record and metadata status, counting every fetch."""

    def __init__(self) -> None:
        self.record: dict[str, Any] = _run_record()
        self.record_status = 200
        self.metadata_status = 200
        self.fetched: list[str] = []
        self.in_flight = 0
        self.peak = 0

    async def _answer(self, label: str, status: int, body: dict[str, Any]) -> httpx.Response:
        self.fetched.append(label)
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        await asyncio.sleep(0.001)
        self.in_flight -= 1
        return httpx.Response(status, json=body)

    async def runs(self, request: httpx.Request) -> httpx.Response:
        return await self._answer("record", self.record_status, self.record)

    async def simdata(self, request: httpx.Request) -> httpx.Response:
        run_id = request.url.path.split("/")[2]
        return await self._answer("metadata", self.metadata_status, _metadata(run_id, DEFAULT_DATASET))

    async def fetches_for(self, *, include_run_records: bool = True) -> list[str]:
        """Load one run and return only the fetches that load made."""
        before = len(self.fetched)
        await load_run_inputs(["r1"], include_run_records=include_run_records)
        return sorted(self.fetched[before:])


@pytest.mark.asyncio
async def test_a_finished_run_is_fetched_once_and_answers_the_same(install: Callable[..., Any]) -> None:
    upstreams = install(_Runs())

    first = await load_run_inputs(["r1", "r2"])
    second = await load_run_inputs(["r1", "r2"])

    assert sorted(upstreams.fetched) == ["metadata", "metadata", "record", "record"]
    assert first == second
    assert assess_runs(["r1", "r2"], first) == assess_runs(["r1", "r2"], second)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["RUNNING", "FAILED", "PROCESSING", None])
async def test_an_unfinished_run_is_never_remembered(install: Callable[..., Any], status: str | None) -> None:
    """Its status can still change, and so can its metadata."""
    upstreams = install(_Runs())
    upstreams.record["status"] = status
    assert await upstreams.fetches_for() == ["metadata", "record"]

    upstreams.record["status"] = "SUCCEEDED"
    assert await upstreams.fetches_for() == ["metadata", "record"]
    assert (await load_run_inputs(["r1"]))["r1"].record == _UpstreamRunRecord.model_validate(upstreams.record)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [404, 503])
async def test_a_failed_fetch_is_never_remembered(install: Callable[..., Any], failure: int) -> None:
    upstreams = install(_Runs())
    upstreams.record_status = upstreams.metadata_status = failure
    assert await upstreams.fetches_for() == ["metadata", "record"]

    upstreams.record_status = 200  # the record recovers first, so only it is remembered
    assert await upstreams.fetches_for() == ["metadata", "record"]
    upstreams.metadata_status = 200
    assert await upstreams.fetches_for() == ["metadata"]
    assert await upstreams.fetches_for() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "updated",
    [
        pytest.param((datetime.now(UTC) + timedelta(hours=1)).isoformat(), id="finished-during-or-after-the-load"),
        pytest.param(None, id="missing"),
        pytest.param("not a date", id="unreadable"),
        pytest.param("2025-11-05T00:01:00", id="no-timezone"),
        pytest.param(["unexpected"], id="wrong-type"),
    ],
)
async def test_metadata_is_not_remembered_unless_the_run_had_already_settled(
    install: Callable[..., Any], updated: Any
) -> None:
    """The record and metadata load side by side, so a run finishing between the two
    could pair a partial metadata read with a SUCCEEDED record. The run is still
    checked normally: a timestamp only the cache reads never excludes it."""
    upstreams = install(_Runs())
    upstreams.record["updated"] = updated

    inputs = await load_run_inputs(["r1"])
    assert inputs["r1"].record_outcome == inputs["r1"].metadata_outcome == _Outcome.OK
    assert await upstreams.fetches_for() == ["metadata"]


@pytest.mark.asyncio
async def test_the_submission_alone_remembers_nothing(install: Callable[..., Any]) -> None:
    """It reads no run record, so it cannot tell whether the metadata is final."""
    upstreams = install(_Runs())
    assert await upstreams.fetches_for(include_run_records=False) == ["metadata"]
    assert await upstreams.fetches_for(include_run_records=False) == ["metadata"]

    await upstreams.fetches_for()  # a precheck learns that the run finished
    assert await upstreams.fetches_for(include_run_records=False) == []


@pytest.mark.asyncio
async def test_every_caller_together_stays_under_the_concurrency_cap(
    install: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(precheck, "get_settings", lambda: SimpleNamespace(precheck_upstream_max_concurrent=4))
    upstreams = install(_Runs())
    batches = [[f"{caller}-{number}" for number in range(10)] for caller in "abc"]

    results = await asyncio.gather(*(load_run_inputs(batch) for batch in batches))

    assert upstreams.peak == 4
    assert len(upstreams.fetched) == 60
    assert all(item.hdf5_file is not None for result in results for item in result.values())


def test_a_full_precheck_does_not_start_every_fetch_at_once_by_default() -> None:
    assert Settings.model_fields["precheck_upstream_max_concurrent"].default < 2 * MAX_VERIFY_RUN_IDS


def _file(run_id: str, dataset_count: int, *, odd_shape: str | None = None) -> HDF5File:
    datasets = [
        HDF5Dataset(name=f"d{index}", shape=[3, 7] if f"d{index}" == odd_shape else [2, 10], attributes=[])
        for index in range(dataset_count)
    ]
    return HDF5File(filename="f.h5", id=run_id, uri=f"uri/{run_id}", groups=[HDF5Group(name="g", attributes=[], datasets=datasets)])


def _succeeded(hdf5_file: HDF5File) -> RunInputs:
    return RunInputs(
        hdf5_file=hdf5_file,
        record=_UpstreamRunRecord(status="SUCCEEDED", simulator="copasi", simulator_version="4.45"),
        record_outcome=_Outcome.OK,
        metadata_outcome=_Outcome.OK,
    )


@pytest.mark.parametrize("dataset_count", [5, 500])
def test_the_shape_check_indexes_each_runs_datasets_a_fixed_number_of_times(
    monkeypatch: pytest.MonkeyPatch, dataset_count: int
) -> None:
    """`HDF5File.datasets` rebuilds a dict on every access. Looking it up once per
    common dataset made the synchronous shape check quadratic on the event loop."""
    datasets_property = HDF5File.__dict__["datasets"]
    builds = 0

    def counting(self: HDF5File) -> dict[str, HDF5Dataset]:
        nonlocal builds
        builds += 1
        result: dict[str, HDF5Dataset] = datasets_property.fget(self)
        return result

    monkeypatch.setattr(HDF5File, "datasets", property(counting))
    inputs = {"r1": _succeeded(_file("r1", dataset_count)), "r2": _succeeded(_file("r2", dataset_count, odd_shape="d1"))}

    result = assess_runs(["r1", "r2"], inputs)

    assert len(result.common_datasets) == dataset_count
    assert [(warning.code, warning.dataset) for warning in result.warnings] == [("shape_mismatch", "d1")]
    # find_common_datasets plus the shape check's index: a few per run, whatever
    # the number of datasets.
    assert builds <= 2 * 3
