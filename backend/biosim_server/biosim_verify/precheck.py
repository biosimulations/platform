"""The shared run-precheck loader and decision.

`GET /verify/runs/precheck` and `POST /verify/runs` both load run inputs through
`load_run_inputs` and both decide dataset overlap with `find_common_datasets`,
which matches on dataset name **and** `sedmlDataSetLabels`. Given the same runs
with metadata, the two routes therefore reach the same overlap verdict.

They do not judge the same set of runs, so the precheck is stricter than the
submission, except for the last item:

* Run IDs: both take 1 to ``MAX_VERIFY_RUN_IDS`` with no duplicates; only the
  precheck also requires ASCII ``^[A-Za-z0-9_-]{1,64}$``.
* Run records: the precheck fetches and classifies each one; the submission
  (``include_run_records=False``) reads none.
* Overlap: the precheck applies it to the runs it judged eligible (``SUCCEEDED``)
  whose metadata loaded; the submission applies it to every run whose metadata
  loaded. Both need at least two such runs before the rule applies.
* The precheck also requires two eligible runs and warns on shape mismatches;
  the submission checks neither.
* Observables: only the submission takes ``observables``, and it answers 400
  when none of them is among the common datasets' labels. The precheck takes
  none, so it cannot predict that 400. The UI never sends ``observables``.

A direct API caller can therefore get ``eligible`` for runs A and B and then a
400 from ``POST /verify/runs`` for A, B and C, when C (excluded here as not
succeeded) has metadata that shares nothing with A and B. Submit only the runs
the precheck kept, as the UI does (``valid_runs`` in ``verify-model.vue``).

How the precheck classifies each upstream outcome:

* Run record 404: excluded as ``not_found``.
* Run record 5xx or other 4xx, timeout, transport error, oversized or invalid
  body, or not loaded inside ``PRECHECK_TIME_BUDGET_SECONDS``: excluded as
  ``upstream_unavailable``.
* Run record loaded with any status other than ``SUCCEEDED``: excluded as
  ``not_succeeded``.
* Metadata unavailable for any reason, the budget included: the run stays
  eligible and a ``metadata_unavailable`` warning names it. The submission skips
  that run's overlap check instead.

`_reject_duplicate_selections` lives here so both routes (and the
simulator-selection routes in `api/main.py`) import one copy.
"""

import asyncio
import functools
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final, Literal, TypeVar

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, ValidationError
from pydantic.alias_generators import to_camel

from biosim_server.biosim_runs.database import DatabaseService
from biosim_server.biosim_runs.models import HDF5Dataset, HDF5File
from biosim_server.biosim_verify.compatibility import find_common_datasets
from biosim_server.common.upstream import fetch_upstream_json, upstream_url
from biosim_server.dependencies import get_database_service, get_http_client, get_simdata_http_client

logger = logging.getLogger(__name__)

# One 30 s upstream hop (the per-phase httpx timeout) plus 10 s of slack, the
# same formula as the run page's budget. Every fetch runs side by side, so one
# hop is the real depth. The httpx timeout restarts on every received chunk, so
# a slow-drip body can outlast it; this budget is the only total deadline.
PRECHECK_TIME_BUDGET_SECONDS: Final[float] = 40.0

_PhaseValueT = TypeVar("_PhaseValueT")


def _reject_duplicate_selections(values: list[str], *, label: str) -> None:
    """400 when a selection repeats: a duplicate has no meaning in a pairwise
    comparison and would only multiply workflow work for one quota unit."""
    duplicates = sorted({value for value in values if values.count(value) > 1})
    if duplicates:
        raise HTTPException(
            status_code=400, detail=f"Duplicate {label} are not allowed: {', '.join(duplicates)}"
        )


class _Outcome(StrEnum):
    """How one upstream fetch ended. Classified, never swallowed."""

    OK = "ok"
    NOT_FOUND = "not_found"
    UNAVAILABLE = "unavailable"


class _UpstreamRunRecord(BaseModel):
    """The three fields the precheck reads from `api.biosimulations.org/runs/{id}`.

    ``email`` and every other upstream field are dropped at parse time and are
    never read, logged, or echoed: the record is public upstream, but the
    submitter's email is personal data the precheck has no use for.
    """

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="ignore")

    status: str | None = None
    simulator: str | None = None
    simulator_version: str | None = None


@dataclass
class RunInputs:
    """What one run contributed to the decision.

    ``record_outcome`` is ``None`` when run records were not requested (the
    submission path). A ``None`` ``hdf5_file`` means the metadata was unavailable
    or invalid: the precheck serves a warning, the submission skips the run.
    """

    hdf5_file: HDF5File | None = None
    record: _UpstreamRunRecord | None = None
    record_outcome: _Outcome | None = None
    metadata_outcome: _Outcome | None = None


class PrecheckExclusion(StrEnum):
    NOT_FOUND = "not_found"
    NOT_SUCCEEDED = "not_succeeded"
    UPSTREAM_UNAVAILABLE = "upstream_unavailable"


class PrecheckIneligible(StrEnum):
    FEWER_THAN_TWO_ELIGIBLE_RUNS = "fewer_than_two_eligible_runs"
    NO_COMMON_DATASETS = "no_common_datasets"


class PrecheckDataset(BaseModel):
    name: str
    shape: list[int]
    sedml_data_set_ids: list[str] = []      # feeds the UI's dataset_var_names (today's source)
    sedml_data_set_labels: list[str] = []   # what find_common_datasets matches on


class PrecheckRun(BaseModel):
    run_id: str
    eligible: bool
    simulator: str | None = None            # "vcell:7.7.0.13" when known (the UI parses id:version)
    run_status: str | None = None           # upstream status, upper-cased, when known
    exclusion: PrecheckExclusion | None = None
    reason: str | None = None               # the UI shows this sentence for an exclusion
    datasets: list[PrecheckDataset] | None = None   # None = metadata unavailable


class PrecheckWarning(BaseModel):
    code: Literal["metadata_unavailable", "shape_mismatch"]
    run_ids: list[str]
    dataset: str | None = None


class RunPrecheckResult(BaseModel):
    runs: list[PrecheckRun]                 # request order
    eligible: bool
    ineligible_reason: PrecheckIneligible | None = None
    common_datasets: dict[str, list[str]]   # find_common_datasets over eligible runs with metadata
    warnings: list[PrecheckWarning] = []


# The per-exclusion sentences the verify-model page shows verbatim.
_NOT_FOUND_REASON: Final[str] = "Run not found in BioSimulations."
_UPSTREAM_UNAVAILABLE_REASON: Final[str] = "Could not check this run. Please retry."


def _not_succeeded_reason(status: str) -> str:
    return f"Run status is {status}; only successful runs can be compared."


def _precheck_datasets(hdf5_file: HDF5File) -> list[PrecheckDataset]:
    """Flatten one HDF5File into the wire datasets, in upstream (group) order."""
    datasets: list[PrecheckDataset] = []
    for group in hdf5_file.groups:
        for dataset in group.datasets:
            raw_ids = next((attr.value for attr in dataset.attributes if attr.key == "sedmlDataSetIds"), [])
            data_set_ids = [str(value) for value in raw_ids] if isinstance(raw_ids, list) else []
            datasets.append(
                PrecheckDataset(
                    name=dataset.name,
                    shape=dataset.shape,
                    sedml_data_set_ids=data_set_ids,
                    sedml_data_set_labels=dataset.sedml_labels,
                )
            )
    return datasets


async def _load_run_record(run_id: str) -> tuple[_Outcome, _UpstreamRunRecord | None]:
    try:
        payload = await fetch_upstream_json(
            get_http_client(), upstream_url("runs", run_id), resource="run record"
        )
    except HTTPException as exc:
        return (_Outcome.NOT_FOUND, None) if exc.status_code == 404 else (_Outcome.UNAVAILABLE, None)
    try:
        return _Outcome.OK, _UpstreamRunRecord.model_validate(payload)
    except ValidationError:
        logger.warning("The upstream run record for %s did not match the precheck contract", run_id, exc_info=True)
        return _Outcome.UNAVAILABLE, None


async def _load_run_metadata(
    run_id: str, db_service: DatabaseService | None
) -> tuple[_Outcome, HDF5File | None]:
    hdf5: HDF5File | None = None
    # The Mongo cache first; a cache failure falls through to the live fetch.
    if db_service is not None:
        try:
            for cached in await db_service.get_biosimulator_workflow_runs_by_biosim_runid(run_id):
                if cached.hdf5_file is not None:
                    hdf5 = cached.hdf5_file
                    break
        except Exception:
            logger.warning("Cached verification metadata unavailable for %s", run_id, exc_info=True)
    if hdf5 is not None:
        return _Outcome.OK, hdf5
    # The live fallback goes through common/upstream on the simdata client, so it
    # gets the response size cap and header isolation. A failure here is a skip
    # for the submission and a warning for the precheck, never a swallowed error.
    try:
        payload = await fetch_upstream_json(
            get_simdata_http_client(), upstream_url("datasets", run_id, "metadata"), resource="run metadata"
        )
        return _Outcome.OK, HDF5File.model_validate(payload)
    except (HTTPException, ValidationError, ValueError):
        logger.warning("Verification metadata unavailable for %s", run_id, exc_info=True)
        return _Outcome.UNAVAILABLE, None


async def _contained(
    fetch: Literal["run record", "metadata"],
    run_id: str,
    load: Callable[[], Awaitable[tuple[_Outcome, _PhaseValueT | None]]],
) -> tuple[_Outcome, _PhaseValueT | None]:
    """Run one fetch so that nothing it raises reaches the task group.

    A task group cancels every sibling when one child raises, so an unexpected
    error in one run's fetch would otherwise void every other run's result. It is
    logged and classified as unavailable here instead. Cancellation is not an
    ``Exception`` and still propagates. ``load`` is a factory, not a coroutine, so
    a task cancelled before it starts leaves no never-awaited coroutine behind.
    """
    try:
        return await load()
    except Exception:
        logger.error("The precheck %s fetch raised for %s", fetch, run_id, exc_info=True)
        return _Outcome.UNAVAILABLE, None


def _finished(
    task: "asyncio.Task[tuple[_Outcome, _PhaseValueT | None]]",
) -> tuple[_Outcome, _PhaseValueT | None]:
    """A completed fetch's result; a fetch the budget cancelled is unavailable."""
    if task.cancelled():
        return _Outcome.UNAVAILABLE, None
    return task.result()


def _log_budget_cut(
    record_tasks: Mapping[str, "asyncio.Task[Any]"], metadata_tasks: Mapping[str, "asyncio.Task[Any]"]
) -> None:
    """Name every fetch the budget cut off.

    Without this line a cut-off fetch is silent: the precheck reports it as
    ``upstream_unavailable`` or a metadata warning, and the submission skips the
    run's overlap check and starts the workflow anyway.
    """
    records = [run_id for run_id, task in record_tasks.items() if task.cancelled()]
    metadata = [run_id for run_id, task in metadata_tasks.items() if task.cancelled()]
    logger.warning(
        "The run-precheck time budget of %s s ran out and its unfinished fetches were cancelled. "
        "Run records not loaded: %s. Metadata not loaded: %s.",
        PRECHECK_TIME_BUDGET_SECONDS,
        ", ".join(records) or "none",
        ", ".join(metadata) or "none",
    )


async def load_run_inputs(run_ids: list[str], *, include_run_records: bool = True) -> dict[str, RunInputs]:
    """Load one entry per requested run, every fetch side by side, inside the time budget.

    Each run record and each metadata fetch is its own task, so a fetch that
    finishes keeps its result when another is still running: a run whose record
    loaded but whose metadata did not stays eligible with a metadata warning,
    rather than losing both. When ``PRECHECK_TIME_BUDGET_SECONDS`` runs out, the
    task group cancels the unfinished fetches and waits for them, the cut-off
    fetches are logged, and each is classified as unavailable. When the caller
    is cancelled (a client disconnect), the task group cancels every fetch too,
    so none of them outlives the request.

    The submission calls this with ``include_run_records=False``: it needs only
    the metadata, and its 400 conditions are unchanged.
    """
    ordered_ids = list(dict.fromkeys(run_ids))
    db_service = get_database_service()
    record_tasks: dict[str, asyncio.Task[tuple[_Outcome, _UpstreamRunRecord | None]]] = {}
    metadata_tasks: dict[str, asyncio.Task[tuple[_Outcome, HDF5File | None]]] = {}
    try:
        async with asyncio.timeout(PRECHECK_TIME_BUDGET_SECONDS):
            async with asyncio.TaskGroup() as group:
                for run_id in ordered_ids:
                    if include_run_records:
                        record_tasks[run_id] = group.create_task(
                            _contained("run record", run_id, functools.partial(_load_run_record, run_id))
                        )
                    metadata_tasks[run_id] = group.create_task(
                        _contained("metadata", run_id, functools.partial(_load_run_metadata, run_id, db_service))
                    )
    except TimeoutError:
        # Only the budget can raise this here: _contained keeps every fetch's own
        # errors inside its task.
        _log_budget_cut(record_tasks, metadata_tasks)

    results: dict[str, RunInputs] = {}
    for run_id in ordered_ids:
        metadata_outcome, hdf5_file = _finished(metadata_tasks[run_id])
        if include_run_records:
            record_outcome, record = _finished(record_tasks[run_id])
            results[run_id] = RunInputs(
                hdf5_file=hdf5_file, record=record, record_outcome=record_outcome, metadata_outcome=metadata_outcome
            )
        else:
            results[run_id] = RunInputs(hdf5_file=hdf5_file, metadata_outcome=metadata_outcome)
    return results


def assess_runs(run_ids: list[str], inputs: Mapping[str, RunInputs]) -> RunPrecheckResult:
    """The pure decision over loaded inputs: per-run exclusions, the shared overlap
    verdict, and the shape and metadata warnings. Request order is kept."""
    runs: list[PrecheckRun] = []
    metadata_unavailable: list[str] = []

    for run_id in run_ids:
        item = inputs.get(run_id) or RunInputs()
        if item.record_outcome is None:
            raise ValueError(
                "assess_runs requires classified run records; "
                "call load_run_inputs with include_run_records=True"
            )
        record = item.record
        simulator = (
            f"{record.simulator}:{record.simulator_version}"
            if record is not None and record.simulator and record.simulator_version
            else None
        )
        run_status = record.status.upper() if record is not None and record.status else None
        if item.record_outcome == _Outcome.NOT_FOUND:
            runs.append(
                PrecheckRun(
                    run_id=run_id, eligible=False, simulator=simulator, run_status=run_status,
                    exclusion=PrecheckExclusion.NOT_FOUND, reason=_NOT_FOUND_REASON,
                )
            )
            continue
        if item.record_outcome == _Outcome.UNAVAILABLE or record is None:
            runs.append(
                PrecheckRun(
                    run_id=run_id, eligible=False, simulator=simulator, run_status=run_status,
                    exclusion=PrecheckExclusion.UPSTREAM_UNAVAILABLE, reason=_UPSTREAM_UNAVAILABLE_REASON,
                )
            )
            continue
        if run_status != "SUCCEEDED":
            status = run_status or "UNKNOWN"
            runs.append(
                PrecheckRun(
                    run_id=run_id, eligible=False, simulator=simulator, run_status=status,
                    exclusion=PrecheckExclusion.NOT_SUCCEEDED, reason=_not_succeeded_reason(status),
                )
            )
            continue
        runs.append(
            PrecheckRun(
                run_id=run_id, eligible=True, simulator=simulator, run_status=run_status,
                datasets=_precheck_datasets(item.hdf5_file) if item.hdf5_file is not None else None,
            )
        )
        if item.hdf5_file is None:
            metadata_unavailable.append(run_id)

    eligible_runs = [run for run in runs if run.eligible]
    metadata_by_run = {
        run.run_id: loaded.hdf5_file
        for run in eligible_runs
        if (loaded := inputs.get(run.run_id)) is not None and loaded.hdf5_file is not None
    }
    # The shared overlap verdict. It only applies once two runs carry metadata:
    # with fewer, the submission skips the check (unchanged 400 conditions) and
    # the precheck reports the metadata warning instead, which never blocks.
    common = find_common_datasets(metadata_by_run) if len(metadata_by_run) >= 2 else {}

    if len(eligible_runs) < 2:
        batch_eligible, ineligible_reason = False, PrecheckIneligible.FEWER_THAN_TWO_ELIGIBLE_RUNS
    elif len(metadata_by_run) >= 2 and not common:
        batch_eligible, ineligible_reason = False, PrecheckIneligible.NO_COMMON_DATASETS
    else:
        batch_eligible, ineligible_reason = True, None

    warnings: list[PrecheckWarning] = []
    if common:
        # HDF5File.datasets rebuilds its whole dict on every access, so index each
        # run once; looking it up per common dataset made this quadratic, run
        # synchronously on the API event loop.
        datasets_by_run: dict[str, dict[str, HDF5Dataset]] = {
            run_id: hdf5_file.datasets for run_id, hdf5_file in metadata_by_run.items()
        }
        for dataset_name in common:
            shapes: dict[tuple[int, ...], list[str]] = {}
            for run_id, run_datasets in datasets_by_run.items():
                dataset = run_datasets.get(dataset_name)
                if dataset is not None:
                    shapes.setdefault(tuple(dataset.shape), []).append(run_id)
            if len(shapes) > 1:
                warnings.append(
                    PrecheckWarning(
                        code="shape_mismatch",
                        run_ids=[run_id for ids in shapes.values() for run_id in ids],
                        dataset=dataset_name,
                    )
                )
    if metadata_unavailable:
        warnings.append(PrecheckWarning(code="metadata_unavailable", run_ids=metadata_unavailable))

    return RunPrecheckResult(
        runs=runs,
        eligible=batch_eligible,
        ineligible_reason=ineligible_reason,
        common_datasets=common,
        warnings=warnings,
    )
