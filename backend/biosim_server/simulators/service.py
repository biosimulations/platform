"""BiosimulatorsService: fetch upstream, validate against the owned contract, trim, cache.

Every fetch goes through ``common/upstream`` on the pooled biosimulators client,
which buys header isolation, the size cap, no redirects, the 404/502/504 mapping
and the ``upstream_resource``/``upstream_outcome`` logging convention. Validation
policy: list entries and ontology terms are skipped individually with a WARNING;
an invalid detail, a non-list body, a non-empty list with zero valid entries, or
an empty registry list is a 502, so the cache serves the last good value instead
of a blank page. An upstream 4xx other than 404 is a 502 as well (see
``_fetch_within_budget``); every other upstream status keeps the shared mapping.

Every fetch also runs inside ``UPSTREAM_FETCH_BUDGET_SECONDS``, a total deadline
the per-phase httpx timeout does not give (see the constant).

Per-simulator version lists and details are keyed by whatever ID an anonymous
caller sends, so three things bound what they cost upstream: a size-limited cache
(``SimulatorResourceCache``), which also remembers 404s; one shared fetch per key;
and at most ``SIMULATORS_UPSTREAM_MAX_CONCURRENT`` such fetches at once. The five
fixed keys are outside that cap: single-flight already holds them to five fetches,
and a flood of made-up IDs must not delay the registry list.
"""

import asyncio
import contextlib
import logging
from collections.abc import Mapping
from typing import Any, Final

import httpx
from fastapi import HTTPException, status
from pydantic import ValidationError

from biosim_server.common.upstream import UPSTREAM_TIMEOUT_SECONDS, fetch_upstream_json_value, upstream_url
from biosim_server.config import get_settings
from biosim_server.simulators.cache import SimulatorResourceCache, SimulatorsCache
from biosim_server.simulators.models import (
    OntologyNamespace,
    OntologyTerm,
    OntologyTermList,
    SimulatorList,
    SimulatorSpec,
    SimulatorVersionList,
)

logger = logging.getLogger(__name__)

CACHE_KEY_SIMULATORS_LATEST: Final[str] = "simulators/latest"


def _ontology_cache_key(namespace: OntologyNamespace) -> str:
    return f"ontologies/{namespace.value}"


CACHEABLE_KEYS: Final[frozenset[str]] = frozenset(
    {
        CACHE_KEY_SIMULATORS_LATEST,
        *(_ontology_cache_key(namespace) for namespace in OntologyNamespace),
    }
)

_ENTRY_SKIPPED: Final[str] = "entry_skipped"
_INVALID_BODY: Final[str] = "invalid_body"

# One upstream hop (the 30 s per-phase httpx timeout) plus 10 s of slack: the
# formula the run page and the precheck use. The httpx timeout restarts on every
# received chunk, so a slow-drip body could otherwise hold a fetch indefinitely,
# and for the two cached resources that fetch is the refresh every cold caller
# shares. A fetch cut off here is a 504, like an httpx timeout.
UPSTREAM_FETCH_BUDGET_SECONDS: Final[float] = UPSTREAM_TIMEOUT_SECONDS + 10.0


async def _fetch_within_budget(
    client: httpx.AsyncClient,
    path: str,
    *,
    resource: str,
    params: Mapping[str, str] | None = None,
    slots: asyncio.Semaphore | None = None,
) -> dict[str, Any] | list[Any]:
    """One fetch inside the budget; the wait for one of ``slots`` counts against it."""
    try:
        async with asyncio.timeout(UPSTREAM_FETCH_BUDGET_SECONDS), slots or contextlib.nullcontext():
            return await fetch_upstream_json_value(client, path, resource=resource, params=params)
    except HTTPException as exc:
        # common/upstream passes any 4xx other than 404 through unchanged. From
        # the public registry that means our side of the contract broke, not the
        # caller's: relaying it would hand a browser a 401 or 403 these routes
        # never send, or a 429 without the Retry-After the router promises.
        if 400 <= exc.status_code < 500 and exc.status_code != status.HTTP_404_NOT_FOUND:
            logger.warning(
                "The upstream %s answered %s; serving 502",
                resource,
                exc.status_code,
                extra={"upstream_resource": resource, "upstream_outcome": "client_error"},
            )
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY, f"The upstream registry refused the request for the {resource}."
            ) from exc
        raise
    except TimeoutError as exc:
        logger.warning(
            "The upstream %s ran past its %s s budget",
            resource,
            UPSTREAM_FETCH_BUDGET_SECONDS,
            extra={"upstream_resource": resource, "upstream_outcome": "timeout"},
        )
        raise HTTPException(status.HTTP_504_GATEWAY_TIMEOUT, f"Timed out while loading the {resource}.") from exc


def _entry_identity(entry: object) -> str:
    """Best-effort naming for a skip WARNING: the simulator id and version, when present."""
    if isinstance(entry, dict):
        return f"{entry.get('id', '<unnamed>')!s} {entry.get('version', '<no version>')!s}"
    return "<non-object entry>"


def _log_skipped(resource: str, identity: str) -> None:
    logger.warning(
        "Skipped an invalid %s entry (%s); serving the rest of the list",
        resource,
        identity,
        extra={"upstream_resource": resource, "upstream_outcome": _ENTRY_SKIPPED},
    )


def _log_invalid_body(resource: str) -> None:
    logger.warning(
        "The upstream %s did not match the owned contract",
        resource,
        extra={"upstream_resource": resource, "upstream_outcome": _INVALID_BODY},
    )


def _invalid_body(resource: str) -> HTTPException:
    _log_invalid_body(resource)
    return HTTPException(status.HTTP_502_BAD_GATEWAY, f"The upstream service returned an unexpected {resource}.")


def _validate_simulator_entries(
    payload: dict[str, Any] | list[Any], *, resource: str, allow_empty: bool = True
) -> list[SimulatorSpec]:
    """Validate a list of simulator specs, skipping invalid entries one by one.

    ``allow_empty=False`` is for the registry list, which is never legitimately
    empty: an empty body there is treated as invalid, like a body whose every
    entry failed validation.
    """
    if not isinstance(payload, list):
        raise _invalid_body(resource)
    if not payload and not allow_empty:
        raise _invalid_body(resource)
    validated: list[SimulatorSpec] = []
    for entry in payload:
        try:
            validated.append(SimulatorSpec.model_validate(entry))
        except ValidationError:
            _log_skipped(resource, _entry_identity(entry))
    # Upstream drift that invalidates every entry must not become a blank page: a
    # non-empty body with zero valid entries is an invalid body, so the cache can
    # serve the last good list instead.
    if payload and not validated:
        raise _invalid_body(resource)
    return validated


def _validate_ontology_terms(payload: dict[str, Any] | list[Any], *, resource: str) -> list[OntologyTerm]:
    if not isinstance(payload, list):
        raise _invalid_body(resource)
    validated: list[OntologyTerm] = []
    for entry in payload:
        try:
            validated.append(OntologyTerm.model_validate(entry))
        except ValidationError:
            _log_skipped(resource, _entry_identity(entry))
    if payload and not validated:
        raise _invalid_body(resource)
    return validated


def _validate_detail(payload: dict[str, Any] | list[Any], *, resource: str) -> SimulatorSpec:
    try:
        return SimulatorSpec.model_validate(payload)
    except ValidationError as exc:
        raise _invalid_body(resource) from exc


class BiosimulatorsService:
    """The read side of the owned simulator contract.

    The client is injected so tests can swap in an ``httpx.MockTransport``; the
    router wires the pooled ``get_biosimulators_http_client``. The list and the
    four ontologies use the fixed-key cache; per-simulator details and version
    lists use the bounded one, because the caller chooses their keys.

    Simulator IDs are lower-cased before anything else. The registry matches them
    case-insensitively and registers them in lower case, so without this every
    spelling of ``vcell`` would be its own cache entry and its own 1.2 MB fetch.
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        cache: SimulatorsCache | None = None,
        resources: SimulatorResourceCache | None = None,
    ) -> None:
        self._client = client
        self._cache = cache if cache is not None else SimulatorsCache(CACHEABLE_KEYS)
        self._resources = resources if resources is not None else SimulatorResourceCache()
        self._resource_slots = asyncio.Semaphore(get_settings().simulators_upstream_max_concurrent)

    async def get_simulators_latest(self) -> SimulatorList:
        """The cached registry list that backs ``/simulators``, ``/simulators/suggest`` and the table."""

        async def load() -> SimulatorList:
            payload = await _fetch_within_budget(
                self._client, upstream_url("simulators", "latest"), resource="simulator list"
            )
            # The registry list is never legitimately empty, so an empty body must
            # not replace the last good list with a blank page.
            return SimulatorList(
                simulators=_validate_simulator_entries(payload, resource="simulator list", allow_empty=False)
            )

        return await self._cache.get(CACHE_KEY_SIMULATORS_LATEST, load)

    async def get_simulator_versions(self, simulator_id: str) -> SimulatorVersionList:
        """Every version of one simulator, cached: the detail page's version selector."""
        simulator_id = simulator_id.lower()
        path = upstream_url("simulators", simulator_id)

        async def load() -> SimulatorVersionList:
            payload = await _fetch_within_budget(
                self._client, path, resource="simulator versions", slots=self._resource_slots
            )
            return SimulatorVersionList(
                simulator_id=simulator_id,
                versions=_validate_simulator_entries(payload, resource="simulator versions"),
            )

        return await self._resources.get(path, load)

    async def get_simulator_version(self, simulator_id: str, version: str, include_tests: bool) -> SimulatorSpec:
        """One version's spec, cached; ``version`` accepts upstream's ``latest`` alias."""
        path = upstream_url("simulators", simulator_id.lower(), version)

        async def load() -> SimulatorSpec:
            payload = await _fetch_within_budget(
                self._client,
                path,
                resource="simulator detail",
                params={"includeTests": "true"} if include_tests else None,
                slots=self._resource_slots,
            )
            return _validate_detail(payload, resource="simulator detail")

        # The quoted path cannot contain "?", so the two variants never collide
        # with each other or with another version.
        return await self._resources.get(f"{path}?includeTests={include_tests}", load)

    async def get_ontology(self, namespace: OntologyNamespace) -> OntologyTermList:
        """The cached, trimmed term list for one ontology (the frontend's name cache)."""

        async def load() -> OntologyTermList:
            payload = await _fetch_within_budget(
                self._client, upstream_url("ontologies", namespace.value), resource="ontology"
            )
            return OntologyTermList(
                namespace=namespace.value,
                terms=_validate_ontology_terms(payload, resource="ontology"),
            )

        return await self._cache.get(_ontology_cache_key(namespace), load)
