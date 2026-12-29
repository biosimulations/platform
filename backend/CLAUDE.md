# CLAUDE.md - Platform Backend Development Guide

This guide covers the backend service. For monorepo orientation (frontend, kustomize, deployment), see the root `CLAUDE.md`. For the integrated local-dev workflow (Mongo + Temporal in containers, backend + frontend native), see the **Local development** section of the root `README.md`.

All commands below assume the working directory is `backend/` (i.e., `cd backend` from the repo root first).

## Project Overview

The platform backend is a distributed microservices application for biosimulation verification and comparison. It runs biological simulations across multiple simulators (AMICI, COPASI, PySCES, Tellurium, VCell) and compares outputs to verify model correctness.

**Version:** 0.10.0
**Python:** 3.13
**Production URL:** [https://biosim.biosimulations.org/docs](https://biosim.biosimulations.org/docs)

## Quick Commands

```bash
# Install dependencies
uv sync

# Run API server locally
uv run uvicorn biosim_server.api.main:app --host 0.0.0.0 --port 8000

# Run worker locally
uv run python -m biosim_server.worker.worker_main

# Run tests
uv run pytest

# Run tests with coverage
uv run pytest --cov=biosim_server

# Type checking
uv run mypy biosim_server

# Single test file
uv run pytest tests/biosim_runs/test_sim_workflow.py -v

# Regenerate the committed OpenAPI artifact after changing any route or model
uv run python -m scripts.generate_openapi
```

Always regenerate the spec with `scripts/generate_openapi.py` rather than by hand.
The demo router is environment-gated (`ENABLE_RBAC_DEMO`, default false), so dumping
`app.openapi()` in a default shell silently deletes `/api/v1/demo/*` from the
artifact; the script forces the flag on so the output does not depend on the
shell it ran in.

## Verification

Run these checks on every changeset before considering work complete (both `biosim_server/` source and the `tests/` suite are in scope):

```bash
# Linting
uv run ruff check .

# Type checking (strict mode)
uv run mypy biosim_server tests

# Tests (exclude integration tests that hit external APIs)
uv run pytest -m "not integration"
```

These are the same checks the repo-root `lefthook.yml` runs on commit/push and that `frontend-ci` / `backend-ci` gate on `main`.

## Architecture

```text
┌─────────────────────────────────────────────────────────┐
│                   REST API (FastAPI)                     │
│                   Port 8000                              │
└─────────────────────────────────────────────────────────┘
                          ↓
┌─────────────────────────────────────────────────────────┐
│          Temporal Workflow Orchestration                 │
│              localhost:7233                              │
└─────────────────────────────────────────────────────────┘
                          ↓
┌─────────────────────────────────────────────────────────┐
│          Worker Processes (Temporal Workers)             │
│              verification_tasks queue                    │
└─────────────────────────────────────────────────────────┘
                          ↓
┌─────────────────────────────────────────────────────────┐
│     MongoDB + Google Cloud Storage                       │
└─────────────────────────────────────────────────────────┘
```

## Directory Structure

```text
backend/
├── biosim_server/
│   ├── api/                    # FastAPI REST endpoints
│   │   └── main.py            # App entry, all endpoints
│   ├── biosim_runs/           # Simulation execution
│   │   ├── activities.py      # Temporal activities (submit, poll, retrieve)
│   │   ├── biosim_service.py  # HTTP client for biosimulations.org API
│   │   ├── database.py        # MongoDB operations for sim runs
│   │   ├── models.py          # Pydantic models (BiosimulatorVersion, etc.)
│   │   └── workflows.py       # OmexSimWorkflow
│   ├── biosim_verify/         # Verification workflows
│   │   ├── activities.py      # generate_statistics_activity (tolerates missing datasets)
│   │   ├── compatibility.py   # find_common_datasets — preflight overlap check
│   │   ├── precheck.py        # Shared run-precheck loader/decision for GET /verify/runs/precheck and POST /verify/runs
│   │   ├── precheck_router.py # GET /verify/runs/precheck
│   │   ├── database.py        # VerificationDatabaseService + Mongo impl (BiosimCompare ledger)
│   │   ├── models.py          # Verification models (incl. VerificationRecord, VerificationType)
│   │   ├── omex_verify_workflow.py  # Multi-simulator OMEX verification
│   │   ├── runs_verify_workflow.py  # Compare existing runs
│   │   └── hdf5_compare.py    # Comparison logic
│   ├── biosim_omex/           # OMEX file handling
│   │   ├── database.py        # MongoDB for OMEX metadata
│   │   ├── models.py          # OmexFile model
│   │   └── omex_storage.py    # Upload/caching logic
│   ├── compatibility/         # OMEX compatibility checking
│   │   ├── models.py          # CompatibilityResponse, EligibleSimulator, etc.
│   │   ├── router.py          # POST /compatibility/check
│   │   ├── omex_parser.py     # Parse OMEX archives for model/algorithm info
│   │   ├── simulator_matcher.py # Match simulators to OMEX requirements
│   │   ├── kisao_data.py      # KiSAO ontology data for algorithm matching
│   │   └── equivalence_categories.yaml # Algorithm equivalence groups
│   ├── simulations/           # Simulation run management (backend-for-frontend)
│   │   ├── activities.py      # Temporal activities (submit, poll, retrieve results)
│   │   ├── models.py          # RunSimulationRequest, ConglomerateStatus, etc.
│   │   ├── router.py          # POST /simulations/run, GET /simulations/{id}
│   │   └── workflow.py        # SimulationRunWorkflow (Temporal)
│   ├── simulators/            # Owned BioSimulators registry contract
│   │   ├── models.py          # SimulatorSpec and friends; camelCase wire names, unknown upstream fields dropped
│   │   ├── cache.py           # Fixed-key stale-if-error cache; size-limited cache for version lists and details
│   │   ├── service.py         # Fetch → validate → trim → cache
│   │   └── router.py          # GET /simulators/*, GET /ontologies/{namespace}
│   ├── common/
│   │   ├── storage/           # GCS file operations
│   │   ├── temporal/          # Temporal client utilities
│   │   ├── hpc/               # SLURM integration
│   │   └── ssh/               # SSH service
│   ├── worker/
│   │   └── worker_main.py     # Worker entry point
│   ├── config.py              # Pydantic Settings
│   ├── dependencies.py        # Global service instances
│   └── version.py             # Version string
├── tests/                     # pytest suite
├── scripts/                   # backend tooling (KiSAO data generation, etc.)
├── docs/                      # backend-specific docs
├── pyproject.toml
├── uv.lock
├── pytest.ini
├── Dockerfile.api
├── Dockerfile.worker
└── .dockerignore
```

## Key API Endpoints

| Endpoint | Method | Purpose |
| --- | --- | --- |
| `/simulators/latest` | GET | The owned, validated BioSimulators registry list wrapped in `SimulatorList` (public; rate-limited per client IP; cached in-process, `Cache-Control: public, max-age=300`) |
| `/simulators/{simulator_id}` | GET | Every version of one simulator wrapped in `SimulatorVersionList` (public; cached in-process; an ID over 64 characters is 422) |
| `/simulators/{simulator_id}/{version}` | GET | One version's owned spec; `include_tests` adds the validation-test results (public; cached in-process; an ID or version over 64 characters is 422) |
| `/ontologies/{namespace}` | GET | Trimmed `{id, name}` terms for EDAM, SBO, KISAO or SPDX wrapped in `OntologyTermList` (public; cached, `public, max-age=300`; unknown namespace is 422) |
| `/verify/runs/precheck` | GET | Checks run IDs for comparability without starting a workflow: per-run exclusions (`not_found`, `not_succeeded`, `upstream_unavailable`), the overlap rule `POST /verify/runs` also applies, and shape/metadata warnings. Stricter than the submission on which runs it judges; `biosim_verify/precheck.py` lists the differences and how each upstream failure is classified. One 40 s budget covers all fetches; a fetch it cuts off is cancelled, logged and classified. Finished runs are remembered in-process for 10 min and shared with the submission (public; no identity resolved; `private, no-store`) |
| `/projects/{id}/page` | GET | Platform-owned project page aggregation (public; rate-limited per client IP; 3 upstream calls) |
| `/runs/{id}/page` | GET | Platform-owned run page aggregation (public; rate-limited per client IP; 4 upstream calls) |
| `/compatibility/check` | POST | Check OMEX archive compatibility with simulators (public; rate-limited; `archive_url` SSRF-restricted) |
| `/simulations/run` | POST | Run simulations for an OMEX archive across selected simulators |
| `/simulations/runs` | POST | List simulation runs (`type=all` public with email redacted; `type=user` scoped to `owner_sub`) |
| `/simulations/{processing_id}` | GET | Get status of a simulation run |
| `/verification_ids` | GET | List verification workflow IDs with summaries (type, start time, OMEX hash, terminal status, whether a report is stored), newest first, paginated (`limit` ≤ 1000, opaque `cursor`, optional `omex_hash` filter; optional auth: ownerless plus caller-owned IDs) |
| `/verify/omex` | POST | Verify OMEX file across simulators (token optional; a valid token persists `owner_sub`) |
| `/verify/{workflow_id}` | GET | Get verification results (token optional; ownerless is public, owned is owner-or-admin) |
| `/verify/runs` | POST | Compare existing biosimulation runs (token optional; a valid token persists `owner_sub`) |
| `/api/v1/me/password-reset` | POST | Issue a short-lived Auth0-hosted password-change URL for the authenticated primary database user (New Universal Login; no email is sent; requires `create:user_tickets` on the server M2M client) |
| `/validation/model` | POST | Validate a model document via the COMBINE API (relay; works with or without auth; rate-limited) |
| `/validation/sed-ml` | POST | Validate a SED-ML document via the COMBINE API (relay; works with or without auth; rate-limited) |
| `/version` | GET | Get API version |
| `/docs` | GET | Swagger UI |

## Database Collections (MongoDB)

- **BiosimOmex** - OMEX file metadata (file_hash_md5, gcs_path)
- **BiosimSims** - Simulation workflow runs (workflow_id, status, results)
- **BiosimCompare** - Verification ledger (workflow_id, verify_type, owner_sub, created, omex_hash, status). Written by `POST /verify/omex` and `POST /verify/runs` before `start_workflow`; `status` is written once by `GET /verify/{workflow_id}` when it first sees the workflow finished; read by `GET /verification_ids` and used by `GET /verify/{workflow_id}` to distinguish "exists but no longer retained" from "not found". The ledger carries identity and terminal status only; the report itself lives in **BiosimVerifyReports**.
- **BiosimVerifyReports** - Durable verification reports (workflow_id, workflow_run_id, owner_sub, workflow_status, saved_at, encoding, uncompressed_bytes, sha256, and either an inline `payload` or a GridFS `file_id`). Written once by `save_verification_report_activity` (write-once: a second save returns False); read first by `GET /verify/{workflow_id}`, which falls back to Temporal when there is no stored report. Reports above `INLINE_PAYLOAD_MAX_BYTES` (1 MB compressed) are stored in the **biosim-verify-reports** GridFS bucket (`.files` + `.chunks`). At Temporal's default payload limit (`limit.blobSize.error`, 2 MB) that tier is unreachable, and it matters only if the limit is raised. The save's argument is the workflow's own result, so a report over the limit fails the save and the workflow's completion alike (`TMPRL1103`; the run stays `RUNNING`) before the store sees it; the store adds no new way for a large report to fail. To land in GridFS, a report would have to compress worse than about 2:1, and the reports in `tests/fixtures/local_data` compress about 8:1. The deployed limit is set in the Temporal server's configuration, not in this repository.
- **BiosimSimulationRuns** - User-facing run records for the `/simulations/runs` listing (one per submission × simulator; run_id, processing_id, name, simulator, email, status, timestamps)

## Key Patterns

### Async Everywhere

All I/O is async: FastAPI endpoints, MongoDB (Motor), HTTP (aiohttp), file ops.

### Temporal Workflows

- `OmexSimWorkflow` - Run single simulator on OMEX file
- `OmexVerifyWorkflow` - Orchestrate multiple simulators in parallel, then compare
- `RunsVerifyWorkflow` - Compare existing runs
- `SimulationRunWorkflow` - Run simulations without comparison (backend-for-frontend)

### Caching

- OMEX files cached by MD5 hash in MongoDB + GCS. A re-upload that reuses an existing row (same owner, or a sibling row for the same hash) first checks `FileService.exists()` and stores the bytes again if they are missing, so a row left pointing at a reset store, another backend or a deleted object is repaired by the next upload. Only a definite not-found counts as missing; any other storage error fails the upload.
- Sim results cached by (file_hash_md5, image_digest, cache_buster)
- Simulator versions cached in memory (aiocache, 1hr TTL) — `BiosimServiceRest`, for submission compatibility
- The simulator registry list and the four ontology dumps cached in-process by `simulators/cache.py`
  (five fixed keys; 10 min fresh; up to 24 h stale-if-error measured from freshness expiry; single-flight
  per key, including when the upstream is down: callers share one refresh task, and after a failed
  refresh the stale value is served without a new upstream attempt for `FAILURE_BACKOFF_SECONDS`, 30 s;
  errors never cached) — backs `GET /simulators/latest` and `GET /ontologies/{namespace}`. A caller with a
  stale value to fall back on waits at most `STALE_WAIT_SECONDS` (2 s) for a running refresh and then gets
  the stale value, so a stalled upstream never holds readers; the refresh keeps running and fills the cache.
  Every registry fetch (cached or not) has a total deadline, `UPSTREAM_FETCH_BUDGET_SECONDS` (30 s httpx
  timeout + 10 s, as for the run page), because the httpx timeout restarts on every received chunk; a
  fetch cut off by it is a **504**
- Per-simulator version lists and details cached in-process by `SimulatorResourceCache` in the same file.
  The caller chooses these keys, so the cache is bounded: 10 min, least recently used out first past 512
  entries or 32 MiB of JSON (a version list takes about 6 times its JSON size in memory). An upstream
  **404** is remembered for 60 s in a separate 1024-entry cache, so made-up IDs cannot evict real ones; no
  other failure is cached, and there is no stale-if-error here. Concurrent callers of one key share one
  fetch. IDs are lower-cased first, because the registry ignores case and every spelling would otherwise
  be its own entry and its own fetch
- Finished runs cached in-process by `biosim_verify/precheck.py`, shared by `GET /verify/runs/precheck`
  and `POST /verify/runs`: the run record and the dataset metadata, for 10 min, at most 1024 runs and
  8 MiB of metadata JSON. Only a run whose record says `SUCCEEDED` is stored, and its metadata only when
  the record's `updated` is at least 1 min before the load began (the two are fetched side by side, so a
  run finishing in between could otherwise leave a partial read in the cache). The submission reads no
  run records, so by itself it caches nothing; after a precheck it needs no upstream call. `PATCH` and
  `DELETE /runs/{id}` through the legacy proxy drop the run; one deleted directly upstream can still
  look eligible for up to 10 min, and the workflow then reports `RUN_ID_NOT_FOUND`
- Both caches are per process, like the rate limiter: a restart empties them and replicas do not share them

### Dependency Injection

Global services in `dependencies.py`:

```python
get_file_service()          # GCS operations
get_database_service()      # MongoDB for runs
get_omex_database_service() # MongoDB for OMEX
get_biosim_service()        # biosimulations.org API client
get_temporal_client()       # Temporal workflow client
```

## Configuration

Environment variables (see `config.py`). All have defaults; override as needed.

### Storage

| Variable | Default | Purpose |
| --- | --- | --- |
| `STORAGE_BACKEND` | `gcs` | Which `FileService` implementation to construct. One of `gcs`, `local`, `minio`. |
| `STORAGE_BUCKET` | `files.biosimulations.dev` | Bucket name (used by `gcs` and `minio` backends). |
| `STORAGE_ENDPOINT_URL` | `https://storage.googleapis.com` | S3-compatible endpoint URL (used by `minio`; e.g., `http://localhost:9000` for a local minio). |
| `STORAGE_REGION` | `us-east4` | Region (used by `minio`). |
| `STORAGE_ACCESS_KEY` | _empty_ | S3 access key (used by `minio`). |
| `STORAGE_SECRET_KEY` | _empty_ | S3 secret key (used by `minio`). |
| `STORAGE_GCS_CREDENTIALS_FILE` | _empty_ | Path to GCS service account JSON (used by `gcs`). |
| `STORAGE_LOCAL_CACHE_DIR` | `./local_cache` | Base directory for the `local` backend and on-disk caches. |

### External APIs

These point at the public biosimulations.org services. Defaults are production; override only to target a staging instance or a mock for tests.

| Variable | Default | Used by |
| --- | --- | --- |
| `BIOSIMULATIONS_API_BASE_URL` | `https://api.biosimulations.org` | `BiosimServiceRest` submission/polling, typed summaries/pages, the run-precheck loader (`GET /verify/runs/precheck` and `POST /verify/runs`), and legacy `/runs` proxies |
| `SIMDATA_API_BASE_URL` | `https://simdata.api.biosimulations.org` | `BiosimServiceRest` — fetch HDF5 outputs; the run-precheck loader's metadata fetch |
| `BIOSIMULATORS_API_BASE_URL` | `https://api.biosimulators.org` | Simulator version metadata (`BiosimServiceRest`) and the owned `simulators` router (`/simulators/*`, `/ontologies/*`) |
| `SIMULATORS_UPSTREAM_MAX_CONCURRENT` | `10` | Version-list and detail fetches in flight at once, per pod. More wait for a slot, inside the 40 s fetch budget (then **504**). The registry list and the ontologies are not counted, so a flood of made-up IDs never delays them. |
| `PRECHECK_UPSTREAM_MAX_CONCURRENT` | `10` | Run-record and metadata fetches in flight at once, per pod, over all callers of the precheck and `POST /verify/runs`. More wait for a slot, inside the 40 s precheck budget. Run records use the 100-connection pool the project and run pages use, so without this ten 10-run prechecks could fill it. |
| `COMBINE_API_BASE_URL` | `https://combine.api.biosimulations.org` | COMBINE validation service, relayed by `/validation/*` |
| `COMBINE_MAX_REQUEST_BYTES` | `20971520` (20 MiB) | Upload cap for `/validation/*`, matching the ingress `proxy-body-size` |
| `COMBINE_MAX_RESPONSE_BYTES` | `16777216` (16 MiB) | Cap on a relayed validation report |

### Why `/validation/*` exists

`combine.api.biosimulations.org` returns **no** `Access-Control-Allow-Origin`
header for any origin, and its preflight answers 200 with no `Access-Control-*`
headers at all. A browser treats that as a denial, so the frontend's
validate-\* utility pages cannot reach it from the client anywhere -- production
included, not only localhost. Relaying server-side moves the request onto the
Platform's own origin, which the frontend is already allowed to call.

It is a **relay, not an owned contract**: the validation report is COMBINE's
schema and we neither model nor validate it. `docs/legacy-api-passthrough-policy.md`
requires that to be justified rather than assumed; the justification is that
alternative here is not a worse contract but a feature that cannot work in any
browser, and there is no Platform concept to own -- the report belongs to the
COMBINE validators. If the Platform grows its own validation, this is deleted
rather than promoted.

Authentication is **advisory** (`get_advisory_user`): validation needs no
identity, so a valid token only raises the rate-limit ceiling and a token that
cannot be validated is treated as absent rather than refused. This differs
deliberately from `get_optional_user`, which rejects an invalid token because on
a *creation* path an expired one would silently produce a public resource -- no
resource is created here, and the frontend attaches the Platform token to every
Platform-bound request, so a lapsed session must not break a public page.

No caller credentials are forwarded upstream. The two upstream paths are
literals, so no caller input reaches the upstream URL.

### Infrastructure

| Variable | Default | Purpose |
| --- | --- | --- |
| `TEMPORAL_SERVICE_URL` | `localhost:7233` | Temporal workflow server |
| `MONGODB_URI` | `mongodb://localhost:27017` | MongoDB connection string |
| `MONGODB_DATABASE` | `biosimulations` | MongoDB database name |

### CORS

| Variable | Default | Purpose |
| --- | --- | --- |
| `CORS_EXTRA_ORIGINS` | _empty_ | Comma-separated list of additional CORS origins appended to the built-in allowlist in `api/main.py`. **Required** for every deployment so the deployed frontend host (e.g. `https://biosim.biosimulations.org`) is allowed. The built-in list only covers local-dev loopbacks and cross-org trusted services — deploy-specific URLs are not hardcoded by design. |

`CORSMiddleware` sets `expose_headers=["Retry-After"]`: without it a cross-origin page cannot read `Retry-After` on a 429 or 503, so the frontend could only fall back to a generic wait. Expose any other response header the browser must read the same way.

Error responses must stay inside `CORSMiddleware`, or the browser reports a CORS error and hides the real status. Starlette renders unhandled exceptions in `ServerErrorMiddleware` — outside CORS, and where `@app.exception_handler(Exception)` is installed too — so `common/server_errors.py` renders them as a JSON 500 inside CORS (then re-raises for logging), like the 413 from `common/upload_limit.py`. Relatedly, the app's `default_response_class` (`common/json_response.py`) renders NaN/±Infinity as `null`: simulator output and verification scores can be NaN, and Starlette's strict encoder used to turn those reports into 500s.

### Legacy runs proxy

Six transparent operations against `BIOSIMULATIONS_API_BASE_URL`: GET/PATCH/DELETE
`/runs/{id}`, GET `/runs/{id}/download`, GET `/runs/{id}/validate`, and GET
`/runs/summary`. They use their own pooled client (`dependencies.get_legacy_http_client`),
separate from the page/summary client, so proxied traffic cannot exhaust the pool the
public pages need.
`GET /runs/{id}/summary` keeps the existing typed `RunSummary` projection,
credential/query isolation, size cap and sanitized upstream errors.

The transparent operations forward caller `Authorization` without local Auth0
validation or platform ownership checks. Authorization belongs to the upstream;
no service credentials are added, and neither caller nor pooled-client cookies
are sent. Requests are attempted once, with no retry and no redirect following.
A returned redirect retains `Location`. Received statuses and opaque bodies,
including 4xx/5xx, are relayed with allowlisted headers. Transport failures before
response delivery are sanitized 502/504; failures after download headers have
been sent abort the stream and close upstream resources.

PATCH forwards raw bytes and the caller's Content-Type; upstream owns field
validation. `LEGACY_PATCH_MAX_BYTES` is **20 MiB**, matching the existing gke/rke
20m ingress ceiling (not the unrelated 16 MiB `UPSTREAM_MAX_RESPONSE_BYTES` cap on buffered *response* bodies). Actual chunks
are counted, including requests without Content-Length. Over-limit requests
return 413 before any mutation is sent. GET and DELETE send no body.

Query bytes retain repeated keys and original escaping. IDs use `upstream_url`:
dot-only IDs are rejected, special characters quoted, and decoded slashes do
not match the single-segment route. Accept and Authorization are allowlisted;
GET also forwards If-None-Match/If-Modified-Since, download additionally Range
and If-Range, and PATCH additionally Content-Type. If-Range travels with Range so a
resumed download with a stale validator gets the full current 200 from upstream,
not a 206 slice of a newer file (RFC 9110 §13.1.5). Connection-nominated headers are stripped.
Host/framing are generated afresh; arbitrary X-* and proxy headers are not sent.

Downloads stream raw bytes (also for non-success bodies), remain open through
downstream iteration, and close on completion, disconnect or failure. Because each one
holds a pooled connection for as long as its reader takes, at most
`LEGACY_DOWNLOAD_MAX_CONCURRENT` (default **32**, per pod) run at once; beyond that a
download is refused with **503** + `Retry-After: 5` before anything is sent upstream
(`legacy_outcome: busy`). The proxy pool holds that many plus 32, so the other
operations, which buffer their bodies and so are never pinned by a slow reader, keep
headroom. A caller who holds every slot can still deny *downloads* to others (there is no
per-IP share); the cap bounds the damage to the download path. Upstream
Content-Encoding is preserved with raw bytes so compression cannot invalidate
Content-Length, Content-Range or ETag. Accept-Encoding is explicitly `identity`,
but compressed responses are still handled correctly. Metadata responses (all
buffered non-download, non-204/304 paths) buffer opaque raw bytes and recalculate
length; they are capped at `UPSTREAM_MAX_RESPONSE_BYTES` raw bytes (the Page
aggregation table below documents that setting's two consumers and their
differing measurement bases). A buffered body that exceeds the cap is refused
with a sanitized **502** (`legacy_outcome: too_large`), never relayed truncated.
The cap is measured on raw wire bytes, not decoded bytes, so `Content-Encoding`
cannot widen it. Downloads stream lazily and are never buffered or capped. Response
headers are limited to Content-Type/Disposition/Length/Range/Encoding,
Accept-Ranges, ETag, Last-Modified, Cache-Control, Expires, Vary, Location and
Retry-After; Set-Cookie and hop-by-hop headers are stripped.

Each operation logs only `legacy_operation`, `legacy_outcome`, `legacy_status`,
`legacy_duration_ms`, and `legacy_bytes`. The proxy suppresses httpx's full-URL
INFO line for its outbound request. Deployment access-log policy remains owned
by the ingress/server; do not enable logs containing credentials or query values.

Contract evidence: read-only inspection of the live
[legacy OpenAPI](https://api.biosimulations.org/openapi.json) on 2026-09-28 found:
PATCH `application/json` / `UpdateSimulationRun` (status, fileUrl, projectSize,
resultsSize), OAuth scopes `write:SimulationRuns` for PATCH and
`delete:SimulationRuns` for DELETE, and DELETE success 204. Collection summaries
are a JSON array with `read:SimulationRuns`; no pagination parameters are
specified. Validation documents 204/400 and `validateSimulationResultsData`.
Download documents 200/301/404. No PATCH size or Range/conditional support is
specified. The proxy's raw-body policy, 20 MiB bound, optional header forwarding
and permissive query relay are platform compatibility decisions, not claims of
additional upstream support. Platform Auth0 tokens are not guaranteed to have
the legacy audience/scopes; upstream 401/403 remain visible. No live mutation
was performed to verify the documentation.

Frontend rollout is separate: switch direct legacy calls and download links to
the platform base URL after deployment. **Run deletion has already switched**: the
Simulations page sends `DELETE` to `${api_url}/runs/{id}`, because the auth0 plugin now
attaches the Platform token only to Platform API requests and a direct legacy call would
go out unauthenticated (401). That frontend build therefore needs a backend release that
includes this proxy already deployed in the same cluster; deploy the backend first. The current legacy summary consumer
expects an array of metadata; it must adapt to the typed platform summary before
switching that URL. Prefer same-origin download navigation; cross-origin fetch
clients must not assume Content-Disposition is exposed by CORS.

### Page aggregation (public page endpoints)

`GET /projects/{id}/page` and `GET /runs/{id}/page` assemble a page from 3-4 upstream
calls each. Both are public (no authentication) and metered — see Rate Limiting — and both
bound what they will buffer from the upstream API this project does not own.

| Variable | Default | Purpose |
| --- | --- | --- |
| `UPSTREAM_MAX_RESPONSE_BYTES` | `16777216` (16 MiB) | Hard ceiling on one upstream response body, on a different measurement basis per consumer. **Page aggregations** (this section): one upstream JSON body's **decoded** size. Fetches ask for `Accept-Encoding: identity`; a body compressed anyway (gzip/deflate) is inflated in 64 KiB steps in `common/upstream.py`, each checked against the cap before it is kept, so peak memory is the cap plus one step whatever the compression ratio (httpx's own decoder inflated a whole network read first, ~64 MiB from one 64 KiB read). Any other or stacked `Content-Encoding` is a 502. **Legacy runs proxy** (see Legacy runs proxy): buffered non-download responses are counted on **raw** bytes through `aiter_raw()` (`biosim_runs/legacy_api.py`), because the proxy relays raw bytes and never decodes them — so a compressed body is capped on the wire, not after expansion. In both consumers a declared `Content-Length` decides nothing, the stream is abandoned the moment the cap is crossed, and a breach is a sanitized **502** (`too_large` in the logs) — never a truncated payload. Provisional pending the representative-payload measurements the page audit asks for; raise it per cluster if a legitimate response exceeds it. |

`UPSTREAM_MAX_RESPONSE_BYTES` is not page-specific: it is the single shared ceiling for
every buffered upstream body the API relays, including the legacy runs proxy's opaque
responses. Both consumers measure the bytes they actually read, so the one setting is
enforced without either consumer widening the other's semantics.

Every platform-owned upstream fetch -- these pages and the typed `GET /runs/{id}/summary`
and `GET /projects/{id}/summary` -- is built afresh in `common/upstream.py`, never through
the pooled client's request builder. httpx stores every upstream `Set-Cookie` in a client's
jar, and a pooled client serves many callers (this one was shared with the legacy runs proxy
until the proxy got its own), so `client.get()`/`client.stream()` would replay one caller's
session (plus any client default headers, auth or query parameters) on another caller's
anonymous request. A public fetch takes only the client's base URL (query defaults and URL
credentials stripped) and timeout, sends a fixed `Accept`/`Accept-Encoding: identity`/
`User-Agent` set, never follows redirects, and never reads the jar. Clearing the jar instead
would race concurrent requests. Any new consumer of `get_http_client()` must build its
requests the same way.

Both pages also carry a total time budget derived from the shared per-phase httpx timeout
(`common/upstream.UPSTREAM_TIMEOUT_SECONDS`, 30 s) and the assembler's real serial depth —
two hops for the project page (identity → embedded run id → satellites) and one for the run
page (identity ∥ satellites) — plus 10 s of bounded local slack: **70 s** and **40 s**. The
httpx timeout is per phase, not per request: the read timeout restarts on every received
chunk, so a slow-drip body can keep one fetch alive well past 30 s, and these budgets are
the only total deadline on page assembly. A budget below the serial depth would cancel
healthy requests; one far above it (the run page's old flat 60 s, sized for two hops) lets
a slow-drip upstream hold the request longer than the assembly needs.

Each page emits one structured record per request (`page`, `page_outcome`, `page_status`,
`page_duration_ms`, `page_identity_duration_ms`, `page_satellites_duration_ms`) and one
per upstream fetch (`upstream_resource`, `upstream_outcome`, `upstream_duration_ms`,
`upstream_bytes`). `log_config.JsonFormatter` copies only allowlisted fields, so no id,
URL, or payload can reach the logs through `extra=`.

### Authentication (Auth0)

All values are **non-secret** and belong in each overlay's `api.env` ConfigMap, never in a
sealed secret. The Management API credentials at the bottom are the exception — they are
credentials, are unset in every overlay today, and are tracked separately (TODO #23).

| Variable | Default | Purpose |
| --- | --- | --- |
| `AUTH_REQUIRED` | `true` | Startup gate. When true, the API refuses to start unless the Auth0 configuration below is complete and well-formed. Set to `false` only to run deliberately without an identity provider. |
| `AUTH0_DOMAIN` | _empty_ | **Bare hostname** of the Auth0 tenant, e.g. `tenant.us.auth0.com`. The issuer (`https://{domain}/`) and JWKS URL (`https://{domain}/.well-known/jwks.json`) are derived from it. A URL or a trailing slash here is a configuration error and is rejected at startup. |
| `AUTH0_AUDIENCE` | _empty_ | The API identifier tokens must carry in `aud`. |
| `AUTH0_ISSUER` | _derived_ | Explicit issuer override. Needed only for a non-Auth0 OIDC provider whose issuer does not follow Auth0's convention (the Keycloak realm used in tests). Must be set together with `AUTH0_JWKS_URI`. |
| `AUTH0_JWKS_URI` | _derived_ | Explicit JWKS URL override. See above. |
| `AUTH0_ROLES_CLAIM` | `https://api.biosimulations.org/roles` | Namespaced claim carrying role names. **Stamped by the Auth0 Post-Login Action** (`auth0/actions/post-login.js`) — without that Action the claim never arrives, every `require_roles` endpoint returns 403, and no admin exists. |
| `AUTH0_EMAIL_CLAIM` | `https://api.biosimulations.org/email` | Namespaced claim carrying the user's email. Also stamped by the Action; `get_current_user` falls back to a plain `email` claim for providers that include one. |
| `AUTH0_EMAIL_VERIFIED_CLAIM` | `https://api.biosimulations.org/email_verified` | Namespaced claim carrying whether that email is verified. Stamped by the same Action. Authorization treats a missing claim as unverified (fail closed). Override only if the Action uses a different namespace. |
| `AUTH0_PERMISSIONS_CLAIM` | `permissions` | Auth0 RBAC access-token claim (array) used by `require_permissions`. Missing/malformed → no permissions (fail closed). Roles never satisfy a permission check. See `docs/auth0-tokens-claims-endpoints.md`. |
| `AUTH0_TRUSTED_ISSUERS` | _empty_ | Optional JSON object mapping `issuer` → `{audiences, jwks_uri}`. When set, token validation uses this **pairing** (an audience trusted for issuer A is not valid for issuer B). When unset, `AUTH0_DOMAIN`/`AUTH0_AUDIENCE` (or `AUTH0_ISSUER`/`AUTH0_JWKS_URI`) remain the single-issuer configuration. |
| `AUTH0_MANAGEMENT_CLIENT_ID` | _empty_ | M2M credentials for the Auth0 Management API: `PATCH`/`DELETE /api/v1/me` (`update:users`/`delete:users`) and `POST /api/v1/me/password-reset` (`create:user_tickets`). **Secret** — sealed-secret path only. Unset in every cluster today, so those endpoints return 503; password reset also requires the M2M application to be authorized for the `create:user_tickets` scope. |
| `AUTH0_MANAGEMENT_CLIENT_SECRET` | _empty_ | See above. |
| `AUTH0_PASSWORD_RESET_CLIENT_ID` | _empty_ | **Non-secret** SPA application client ID used as the `client_id` for the hosted password-change ticket (`POST /api/v1/me/password-reset`). Blank disables the endpoint (503). Not the M2M client ID. Configure New Universal Login and the SPA's Application Login URI in Auth0 before enabling. |
| `AUTH0_AUTH_TIME_CLAIM` | `auth_time` | Namespaced/standard claim carrying the end-user's last **interactive** authentication time. Read into `AuthenticatedUser.auth_time`; used only by the password-reset step-up gate. Missing/malformed → no evidence (fail closed). |
| `AUTH0_PASSWORD_RESET_REQUIRE_RECENT_AUTH` | `false` | Step-up gate on `POST /api/v1/me/password-reset` (decision D-12). When true, the token must carry an `auth_time` no older than the max age below, else **403** and no ticket. Needs the Post-Login Action to stamp the claim, so it ships off; the startup gate WARNs while the reset endpoint is configured without it. **Must be `true` in any overlay that sets `AUTH0_PASSWORD_RESET_CLIENT_ID`** (see Password-reset enablement below). A refreshed token or `iat` is deliberately not accepted as evidence. |
| `AUTH0_PASSWORD_RESET_MAX_AUTH_AGE_SECONDS` | `300` | How fresh that interactive authentication must be. Must be positive (validated at startup). |

**Per-cluster configuration:**

| Overlay | Auth0 configuration | Notes |
| --- | --- | --- |
| `biosim-gke` | tenant + audience set | Production tier. |
| `biosim-rke` | tenant + audience set | Prod tier; also backs the `biosim-rke-frontend-dev` preview frontend. |
| `biosim-local` | _record the Step 2 decision here_ | |

**Failure modes:**

| Condition | Result |
| --- | --- |
| Missing/malformed config, `AUTH_REQUIRED=true` | Pod refuses to start; `kubectl logs` names the variable. |
| Missing/malformed config, `AUTH_REQUIRED=false` | Pod starts; endpoints behind `get_current_user` return **503**. |
| Auth0 unreachable, warm JWKS cache | Tokens still validate for up to 24 h; a WARN is logged per request. |
| Auth0 unreachable, cold JWKS cache | **503** with `Retry-After: 10`. |
| Invalid, expired, or wrongly-audienced token | **401**. |
| Signed token with **no `exp`** claim, or a non-numeric one | **401** (`missing_exp` / `invalid_exp`). python-jose does not require `exp` by default; its `require_exp` option runs only after the JWKS lookup and lets `"exp": null` through, so the presence and type check is explicit and runs first. |
| Signed token whose `sub` has leading/trailing whitespace (or is whitespace-only) | **401**. Identity keys are never rewritten; `owner_sub` comparisons stay exact. |
| Token from a trusted issuer that is not the configured tenant | `GET /api/v1/me`: **200**, JWT-only profile, no Management call or enrichment. `PATCH`/`DELETE /api/v1/me`: **403**, no Management call. |
| `POST /api/v1/me/password-reset` with `AUTH0_PASSWORD_RESET_REQUIRE_RECENT_AUTH=true` and missing/stale/future `auth_time` | **403**, no ticket. |
| Valid token, missing role | **403**. |
| Valid token, missing required permission/scope | **403**. |
| Management API (`PATCH`/`DELETE /api/v1/me`) rate-limited (429) through all retries | **503** with `Retry-After`. |
| Management API 5xx or transport failure through all retries | **502**. |
| Password reset unconfigured (`AUTH0_DOMAIN`, `AUTH0_PASSWORD_RESET_CLIENT_ID`, or Management credentials blank) | **503** `Password reset is unavailable`. |
| Password-reset ticket 429 (Auth0 rate limit) | **503** with `Retry-After` set to Auth0's own `Retry-After` (rounded up, clamped to 30 s), or 10 s when it sends none; issuance is deliberately not retried (non-idempotent). |
| Auth0 token endpoint 429 (any Management-backed route) | **503** with `Retry-After`, for the caller that hit it **and** every caller during the shared refresh cooldown. The cooldown lasts as long as the delay advertised (Auth0's `Retry-After` as above, never under the 5 s cooldown), so concurrent callers are all sent back at the same moment and none re-posts to the token endpoint before then. One token request per throttling event per pod. |
| Password-reset ticket/token non-429 4xx, 5xx, transport, malformed or unsafe URL | **502** generic; upstream body is never logged or returned. |
| Valid token, non-`auth0\|` sub, or issuer ≠ `https://AUTH0_DOMAIN/` | **403** `Password reset is unavailable for this account`. |

**Password-reset enablement — merge-ready is not deploy-enabled.** Ticket issuance needs
`AUTH0_DOMAIN`, `AUTH0_PASSWORD_RESET_CLIENT_ID` and both Management API credentials;
any one blank is a 503. As of 2026-10-02 no overlay sets the reset client ID or the
Management credentials (no `api.env` entry, no `SealedSecret` key, no `secretKeyRef`), so
issuance is off in every cluster. That is the **only** condition under which the `false`
default of `AUTH0_PASSWORD_RESET_REQUIRE_RECENT_AUTH` is acceptable (D-12 in
`docs/auth0-p2-decisions.md`). Enabling issuance in any overlay requires, in the same
change:

1. `AUTH0_PASSWORD_RESET_REQUIRE_RECENT_AUTH=true` in that overlay's `api.env`. Setting the
   client ID without it is a **deployment blocker**: the startup WARN is a backstop, not
   an approval, and `kustomize/README-config.md` checklist step 6 fails on it.
2. A Post-Login Action that stamps the user's last interactive authentication time onto
   the **access token** under the claim `AUTH0_AUTH_TIME_CLAIM` names.
   `auth0/actions/post-login.js` does not do this today. If the tenant will not set a
   reserved OIDC claim name on access tokens, stamp a namespaced claim and point
   `AUTH0_AUTH_TIME_CLAIM` at it.
3. A tested interactive re-authentication step in whatever client calls the endpoint
   (force a fresh sign-in, e.g. `max_age`/`prompt=login`, immediately before requesting a
   ticket). A silently refreshed access token has a new `iat` but no new sign-in: `iat`
   is never accepted as evidence, so without this step every reset is a 403.
4. The Management M2M application authorized for `create:user_tickets`, with its
   credentials delivered through the sealed secret (`kustomize/README-config.md` → "Adding
   a new secret"), and the SPA's client ID in `api.env`.

**Known limitation: custom domains.** Issuance works only for tokens whose issuer is exactly
`https://{AUTH0_DOMAIN}/`, and only accepts a returned ticket URL whose host is exactly
`AUTH0_DOMAIN`. A tenant served under an Auth0 custom domain (tokens issued by the custom
domain, `AUTH0_ISSUER` set to it, `AUTH0_DOMAIN` left as the canonical tenant domain the
Management API needs) therefore gets **403** for every caller, or **502** if Auth0 returns the
ticket on the custom host. This is deliberate (`reset_my_password` in `users/router.py`
keeps the stricter domain-only rule instead of `_configured_tenant_issuers`), and harmless
while issuance is off everywhere. Before enabling reset on a custom-domain tenant, decide
which issuer and ticket host are acceptable and change both checks together.

**Enablement gate (separate from merging, run in an approved environment before
exposing the capability or any UI that calls it):** decode a live access token and confirm
the claim is present and current after an interactive sign-in and unchanged after a silent
refresh; confirm the endpoint returns 403 without fresh evidence; redeem one ticket end to
end on a test account. No live account mutation is authorized by merging. The profile
page's existing "Send Password Reset Link" calls Auth0's public
`/dbconnections/change_password` email flow, not this endpoint, and is unaffected.

**Anonymous `POST /simulations/run` (P1 #9 Option B).** This endpoint stays
reachable without a bearer token, paired with the workflow rate limiter
(P1 #10). The production frontend currently submits runs without an
`Authorization` header, so requiring auth here would break the UI. Authenticated
API clients still have their token's `sub` persisted as `owner_sub`. Anonymous
and frontend-originated runs persist `owner_sub = NULL` until the frontend
attaches tokens. This is an explicit product decision, not an omission.
Revisit when the frontend sends bearer tokens (that is the gate for Option A).

**Anonymous `/verify/*` (legacy API).** The verification endpoints serve the
legacy API, which has no authentication, so all of them work without a token.
The pattern is the same as `POST /simulations/run`, using `get_optional_user`:

- `POST /verify/omex` and `POST /verify/runs` accept anonymous callers. With no
  token the verification is **ownerless** (`owner_sub = NULL`; an uploaded
  archive is stored `visibility=public`). With a valid token the caller's `sub`
  is persisted as `owner_sub` (archive `private`). Both are rate-limited by the
  shared workflow budget (anonymous callers are keyed on client IP).
- `GET /verify/{workflow_id}`: an ownerless verification is readable by
  anyone. One started with a token stays owner-or-admin: **401** without a
  token, **403** for another user.
- A **present-but-invalid token is rejected with 401**, never downgraded to
  anonymous. Omit the `Authorization` header entirely to call anonymously; in
  Swagger, use *Authorize → Logout* to clear a stale token.
- **Selection bounds.** One request is one workflow-start quota unit, so the
  work it can buy is bounded (`MAX_VERIFY_*` in `biosim_verify/models.py`): at
  most **10** `biosimulations_run_ids` and **10** `simulators` (more → **422**,
  published as OpenAPI `maxItems`). Duplicate run IDs or simulator strings, and
  two simulators that resolve to the same `id:version` (e.g. `copasi` and
  `copasi:<latest>`), → **400**. The same limits apply to anonymous and
  authenticated callers, and all of these are rejected before any storage
  write, metadata lookup, ledger row or workflow start. Simulators are resolved
  before the uploaded archive is stored, so a bad simulator costs no write.

**Upload limits.** The OMEX cap is **100 MiB (104,857,600 bytes)**
(`omex_storage.MAX_OMEX_BYTES`). Multipart bodies are bounded *while they are
received* (`common/upload_limit.py`: the cap plus 64 KiB of framing) and
rejected with **413** -- before authentication, rate limiting, or any handler
runs, because FastAPI otherwise parses and spools the whole form first. A
declared over-limit `Content-Length` is refused without reading the body; a
missing or understated one cannot bypass the count. Spooled temp files are
closed on rejection and on client disconnect. The file content is then
re-checked exactly by `read_upload_capped`, and `archive_url` downloads are
streamed against the same cap. Public ingresses additionally cap request bodies
at `20m` (`proxy-body-size`). Internal worker/storage reads (local-file and raw
helpers, worker archive reads) are not HTTP ingestion and are not covered.

Both POST handlers persist a ledger row in `BiosimCompare` before starting the
Temporal workflow. Temporal unavailable returns **503**, not 404. The frontend
does not call `/verify/*`.

**`GET /verification_ids`** is the listing endpoint for verification workflow
IDs. Anonymous callers see only ownerless rows (null or missing `owner_sub`);
authenticated callers see those rows plus their own. Administrators get no global
listing bypass. Invalid credentials return 401 rather than anonymous access;
authentication infrastructure failures retain the existing fail-closed behavior.
Returns one bounded page at a time, newest first (`created` descending,
`workflow_id` ascending):
`{"verification_ids": [...], "verifications": [...], "next_cursor": ...}`.
`verifications` is the same rows in the same order as `verification_ids`, each a
`VerificationSummary` of `workflow_id`, `verify_type`, `created` (UTC, with offset),
`omex_hash`, `status` and `report_stored` -- never `owner_sub`. It is a **flat list**: one archive's
verifications can straddle pages, so clients group by `omex_hash` themselves.
`report_stored` says whether **BiosimVerifyReports** holds the row's report: one indexed
`$in` read per page, projecting `workflow_id` only, so nothing is decoded and a corrupt
report still counts as stored. It is a hint, never a reason to fail the listing: no store
configured, a store error or a read past `_STORE_CALL_TIMEOUT_SECONDS` (5 s) all give
`null` (unknown), and the warning names no ID. `false` with a terminal `status` is the
case the frontend marks "Report not saved": nothing outlives Temporal retention for that
run, so once its history is gone `GET /verify/{workflow_id}` answers 404 "no longer
retained". It is **not** evidence that the results are gone already: until retention
ends the GET still serves them from Temporal, and its catch-up save then flips the flag
to `true`. The listing cannot tell the two apart, so the frontend says "Results expired"
only on that 404. The flag also covers a verification that failed by exception (never
stored, by policy), which is marked as soon as its `FAILED` status is recorded, although
until retention ends opening it still shows the failure, with no results.
`omex_hash` (32 lowercase hex chars, else **422**; the same MD5 as
`OmexFile.file_hash_md5` and `/compatibility/check`'s `omex_id`) narrows the page to
one archive, inside the caller's visibility, served from a compound
`(omex_hash, created, workflow_id)` index.
Successful responses carry `Cache-Control: private, no-store`.
`limit` defaults to **100** and may not exceed **1000** (otherwise **422**).
Pass a page's `next_cursor` back as `cursor` for the next, older page;
`next_cursor` is `null` on the last page, and a malformed `cursor` is **400**.
A cursor is unpadded base64url of `"<created ISO 8601>\n<workflow_id>"` --
not JSON, whose escaping would make its length depend on the ID's content.
The route accepts up to `VERIFICATION_CURSOR_MAX_LENGTH` (**1370**) characters:
the token for a workflow ID at Temporal's 1000-byte ID limit
(`MAX_WORKFLOW_ID_BYTES`), so every stored ID -- including any written before
the prefix bound -- yields a cursor the route accepts. New IDs stay within that
limit because `workflow_id_prefix` is capped at **200** characters
(`WORKFLOW_ID_PREFIX_MAX_LENGTH`; more → **422**).
Callers that want their visible history follow `next_cursor` with the same identity;
restart pagination after login/logout. Each request applies visibility in Mongo before
one projected `limit + 1` read, using the existing owner/sort indexes. Hidden rows do not
supply cursor anchors or lookahead. Cursors are decodable positions, not credentials:
replaying or forging one never widens the current caller's scope.
Ownerless IDs/results remain public. Owned IDs can contain private caller-chosen prefixes
and are listed only to their owners; result access remains owner-or-admin. Existing
owned rows are protected without renaming IDs or backfilling data. Missing-owner rows
remain public; do not infer ownership from their labels. Clients discovering their own
private verifications must now authenticate. Before rollout, invalidate any deployed
cache of the former all-rows listing if one exists: new headers cannot remove historical
cached or scraped data. No live cache invalidation is implied by this code change.
Keep logs limited to count/has-more, never IDs, subjects, raw cursors, or credentials.
503 when the
ledger service is unavailable.

**`omex_hash` on the ledger row.** `POST /verify/omex` always stores the
server-computed MD5 of the upload. `POST /verify/runs` derives it from the platform's
own `BiosimulatorWorkflowRun` cache (`file_hash_md5`) when every cached run agrees on
one archive; runs known only to biosimulations.org carry no hash. Only when nothing
is cached does an **authenticated** caller's `omex_hash` query parameter get stored
(its row is scoped to them, so a wrong tag is visible only to them). It is ignored
for anonymous callers, whose rows are public -- otherwise anyone could tag unrelated
runs with a real archive's hash for every user who filters by it -- and ignored when
the cached runs come from different archives. The parameter is pattern-validated
(**422**) before any work either way.

**`status` on the ledger row** is the terminal `VerifyWorkflowStatus` (`COMPLETED`,
`FAILED`, `RUN_ID_NOT_FOUND`), written **once** by `GET /verify/{workflow_id}` the
first time it observes the workflow finished -- after the ownership check, on the
recovered-from-history paths too (unless the history scan fails, in which case the
status is a guess and is left unrecorded for a later GET to settle), with a guarded
`update_one({"status": None})` so
the first observed status sticks and rows written before the field existed are
covered. Nothing is written at insert and a ledger error never fails the GET.
`null` in the listing therefore means "not yet observed as finished": still running,
never polled, or polled only after its Temporal history expired **and** with no stored
report (a stored report is served and recorded, so that path no longer 404s). A client
that needs a live status still has to poll `GET /verify/{workflow_id}`.

**`GET /verify/{workflow_id}` reads the report store first.** A stored report is
served even when Temporal is unreachable or has forgotten the workflow, and ownership
is checked on the store hit before anything is returned. When there is no stored report
the endpoint falls back to Temporal as before; if Temporal then answers NOT_FOUND, the
answer depends on how the store read went:

| store read | Temporal | answer |
| --- | --- | --- |
| miss (nothing stored) | NOT_FOUND | **404** -- "no longer retained" when the ledger row is visible, else generic "not found" |
| store unreachable | NOT_FOUND | **503 with `Retry-After: 5`** -- waiting may fix it |
| corrupt stored report | NOT_FOUND | **503 without `Retry-After`**, but only for a caller the ledger says may see it; anyone else gets the generic 404 |

The 503 matters: a corrupt or unreadable store is repairable, and answering 404 there
would make a client discard a verification that is still recoverable. The two 503s are
deliberately not identical: only the outage carries a retry hint, because telling a
client to retry corruption would just make it poll a permanent failure.

The corruption diagnostic is itself a disclosure -- it confirms a stored report exists
-- so `_caller_may_see_verification` applies the same visibility rule the 404 detail
uses (ownerless is public, owned is owner-or-admin) before it is served. A ledger that
cannot answer is treated as "no", so a failed lookup never becomes a disclosure. An
unreachable store discloses nothing, which is why it needs no such check. The gate keeps
a damaged copy from disclosing more than a healthy miss; it does not hide existence in
general. A readable stored report answers a non-owner **401/403** after an ownership
check, exactly as a live workflow does, and workflow IDs are UUID4.

**Repairing a corrupt stored report is a manual step.** The store is write-once, so
nothing replaces a corrupt copy: after a `CORRUPT` read the catch-up save is skipped,
and a save would only find the existing document and return False. While Temporal
still has the execution, the GET answers from Temporal and the caller sees nothing
wrong; once retention ends, that verification answers the corrupt 503 for good.
Repair it while Temporal still has the result:

1. **Find it.** Every GET that reads it logs
   `Stored verification report is corrupt <workflow_id>: <reason>`.
2. **Confirm Temporal can still produce the result.** `temporal workflow describe
   --workflow-id <workflow_id>` must show a closed execution, and
   `GET /verify/<workflow_id>` as the owner or an admin must return 200 with the
   report. If Temporal has already forgotten it, **stop**: deleting the document turns
   a 503 into a 404 and discards the only bytes left to recover by hand.
3. **Back it up.** In `mongosh`:
   `db.BiosimVerifyReports.aggregate([{$match: {workflow_id: "<id>"}}, {$merge: {into: "BiosimVerifyReportsQuarantine"}}])`.
   Note the document's `_id` and `sha256`, and its `file_id` if it is a GridFS report.
4. **Delete exactly that document:**
   `db.BiosimVerifyReports.deleteOne({_id: <_id>, sha256: "<sha256>"})`, and check that
   `deletedCount` is 1. Matching on both fields deletes the document you inspected
   and nothing else. Leave any GridFS file in place for now.
5. **Re-save it.** Call `GET /verify/<workflow_id>` again as the owner or an admin. The
   store read is now a miss, so the GET answers from Temporal and its catch-up save
   writes a fresh document.
6. **Check.** The new document has a new `saved_at` and the next GET logs no
   corruption. Then delete the old GridFS file (`biosim-verify-reports.files` and
   `.chunks`) and the quarantine copy. If no new document appears, the history holds
   no computed result (see the policy below), so there is nothing to store; the
   verification will answer 404 "no longer retained" after retention.

Automatic repair (replacing the document when a read was `CORRUPT` and a computed
result is in hand) is deliberately not built in: it needs a replace path that weakens
the write-once invariant concurrent saves rely on, and belongs in its own change.

**A store outage costs the GET one bounded wait.** The Mongo client sets no
`serverSelectionTimeoutMS`, so each call to an unreachable Mongo would otherwise wait
out pymongo's 30 s default. Each report-store call on this path (the read and the
catch-up save) is wrapped in `asyncio.timeout(_STORE_CALL_TIMEOUT_SECONDS)` (5 s), and
a read that runs past it counts as "store unreachable". The catch-up save runs only
after a read that answered "nothing stored": after an outage it would wait on the same
store again, and after a corrupt read a document already exists, so the write-once
save could only return False. The pre-existing ledger status write is not bounded, so
the worst case with Temporal healthy and Mongo down is about 5 s plus 30 s.

**Recovery from a failed execution** rebuilds an output from the start input, which
carries no results. Before persisting it, the endpoint scans the workflow history for
the `save_verification_report_activity` scheduled event, whose argument is the output
the workflow computed. What it serves and whether it writes:

| scan result | serve | save report | record status |
| --- | --- | --- | --- |
| computed result found, identity matches, terminal | that result | yes | yes |
| searched, found none | rebuilt shell | no | yes |
| scan failed, or hit `_HISTORY_SCAN_EVENT_LIMIT` | rebuilt shell | no | **no** |
| computed result found, identity differs (`MISMATCH`) | rebuilt shell | no | yes |
| computed result found, not terminal | rebuilt shell | no | yes |

The last four leave the write-once slot free so the real result can still be stored
later; a skipped write is retried by the next GET, while a wrong write cannot be undone.
Note that a history recorded before the save step existed never schedules the activity,
so "searched, found none" is evidence rather than proof that nothing was computed.

**A successful query can also produce a shell.** When the query answers but still says
`IN_PROGRESS` for an execution Temporal reports as terminal, `_reconcile_terminal_status`
synthesizes a `FAILED` status so the caller stops polling. That status was never
computed by the workflow, so the GET remembers whether the query was terminal *before*
reconciliation and passes that as `has_computed_result`; the reconciled shell is served
but never stored. A genuine workflow-produced `FAILED` with empty statistics is still
a computed result and is saved.

**Policy: a verification that failed by exception is never stored.** This covers
anything that closed the workflow before an exit point: an activity that raised, a
termination, a timeout. Both paths agree. The successful-query path passes
`has_computed_result=False` for a reconciled status, the recovery path finds no save
in history, and `_catch_up_save` refuses either output whatever it carries. The
ledger still records `FAILED`, so the listing is right, but after retention
`GET /verify/{workflow_id}` answers 404 "no longer retained" instead of the shell.
This is intended. The write-once slot belongs to a computed result, and an execution
that never computed one can still produce one: `temporal workflow reset` re-runs it
under the same workflow ID, and that run's save must find the slot free. The shell
carries no results, only the status the ledger already has and a generic error, so
storing it would risk a real result for no new information.

The converse holds too: once a report is stored, it is what the GET serves, because the
store is read before Temporal is asked. Resetting a verification that already has a
stored report re-runs the workflow, but the new run's save returns False and the GET keeps
serving the original report. To replace it, wait for the new run to finish and then follow
the repair procedure above (back up and delete the document); the next GET stores the new
run's result from Temporal.

The ledger status follows the same rule for the same reason: only the scan can tell
whether a comparison finished, so when the scan fails the shell's `FAILED` status is a
guess, and recording it would freeze that guess in the listing where nothing retries it.
`_computed_output_from_history` therefore returns a `_HistoryScan` outcome alongside the
output -- `FOUND`, `NONE`, `MISMATCH` or `FAILED` -- and only `FAILED` suppresses the
status write. A later GET that can read the history records the real status instead.

**A decoded result must belong to the execution it came from.** The caller is
authorized against the shell rebuilt from the start input, and the decoded output then
replaces that shell and is written to the write-once store, so `_belongs_to_execution`
checks four things against that shell: `workflow_id`, `workflow_run_id`, `owner_sub`,
and that the status is terminal. Any failure is treated exactly like "no proof": the
shell is served and nothing is written. Otherwise a payload from another execution
would be stored permanently under the wrong identity, and `owner_sub` is what the
store's ownership check reads.

All four are required rather than best-effort. `expected_owner_sub` is a required
argument so a call site cannot silently omit it. The run id must be present on both
sides and equal: every exit point in both workflows sets it and the execution
description always carries it, so a payload without one cannot be proven to be this
run's. The status must be terminal because the persist activity is scheduled only at a
finished exit point, so a non-terminal payload is a mid-flight snapshot, not a result.
The scan is also bounded by `_HISTORY_SCAN_EVENT_LIMIT` (5000 events), far above what
the request limits (`MAX_VERIFY_RUN_IDS` and `MAX_VERIFY_SIMULATORS`, both 10) allow, so
it only protects GET latency on a history that grew some other way; running past the cap
counts as a failed scan.

**A stored report must belong to the row it was read from.** The SHA-256 digest proves
the bytes are intact, not that they belong to this document: a partial restore or a bad
migration can pair one report's bytes with another's index fields. Every field the GET
acts on comes from the index side -- `owner_sub` decides authorization,
`workflow_status` is copied into the ledger, `workflow_id` is what the caller asked for
-- so `_check_document_identity` compares the decoded report's `workflow_id`,
`owner_sub`, `workflow_run_id` and `workflow_status` against the document, exactly
(an unset run id on one side only is a mismatch: `save` copies all four from the
payload), and raises `ReportCorrupt` on any disagreement. It also rejects a report
that is not terminal, which `save` never writes: served from the store, it would
answer `IN_PROGRESS` before Temporal is asked, forever, and nothing would flag it for
repair. Either way the result surfaces as the corrupt 503, which the repair procedure
above starts from, rather than as a report served under the wrong identity.

**Report persistence retries without a cap.** `SAVE_REPORT_RETRY_POLICY` sets
`maximum_attempts=0`, so a transient storage failure keeps the workflow open instead of
closing it. A cap would close the workflow during an outage and start the Temporal
namespace's retention clock with no stored report, turning a recoverable outage into
permanent loss; a workflow that keeps retrying also keeps its history, so the result
stays recoverable.

Only a failure a retry cannot fix escapes that loop. `save_verification_report_activity`
marks two cases non-retryable: a worker with no report store configured, and a
`ValueError` from `VerificationReportStore.save` (an unfinished report, or one that
cannot be serialized). `save_verification_report` catches either one, logs
`Failed to save verification report for workflow <id>; the verification result is
unaffected.`, and returns -- the workflow then completes with its own status
(`COMPLETED`, `FAILED`, or `RUN_ID_NOT_FOUND`) rather than failing on the save. Nothing
is marked blocked and nothing is retried further; the report is simply not stored yet.
That is recoverable, because the output is still in Temporal history: a later
`GET /verify/{workflow_id}` finds no stored report, reads the output from history, and
saves it while the history is still retained.

**Monitoring the save: two log lines for two different failures.**

- `Failed to save verification report for workflow <id>; the verification result is
  unaffected.` (workflow log): the save gave up on a non-retryable failure. The report
  is not stored; a GET catches it up while the history is retained.
- `Saving the verification report for <id> failed on attempt <N> and will be retried:
  <error>` (activity log, WARNING, from attempt `SAVE_REPORT_WARN_FROM_ATTEMPT` = 3):
  a save stuck in the unlimited retry loop. This is the main failure mode of uncapped
  retries. A permanent fault such as a Mongo authorization error retries every 30 s
  forever and never reaches the first line. The workflow stays open while its query
  already says `COMPLETED`, so the API looks healthy.

Fix the cause (credentials, roles, connectivity) and the pending save completes on its
own. Do not terminate the workflow: that closes it with no stored report and starts
the retention clock. Faults like these are deliberately left retryable for exactly
that reason; marking them non-retryable would turn an operator fix into data loss.

Without the logs, `temporal workflow describe --workflow-id <id>` shows the pending
`save_verification_report_activity` with its attempt count and last failure (the
Temporal UI shows the same). To catch stuck saves in bulk, alert on verification
workflows still running long after they should have finished, e.g.
`temporal workflow list --query "WorkflowType = 'OmexVerifyWorkflow' AND
ExecutionStatus = 'Running' AND StartTime < '<cutoff>'"`, and the same for
`RunsVerifyWorkflow`. Pick the cutoff above your longest normal verification.

**Which token to send:** the Platform API is an OAuth resource server and
accepts **access tokens** only. Do not send an OIDC ID token in
`Authorization`. Full contract: `docs/auth0-tokens-claims-endpoints.md`.

**POST /projects/reindex (P1 #15): keep-and-harden.** The endpoint stays. It is
the only HTTP path that can rebuild the project search index without cluster
access. It remains disabled by default (`PROJECT_REINDEX_TOKEN` unset → 503)
and compares the bearer token with `secrets.compare_digest` on UTF-8 bytes.

### Rate Limiting

All values are **non-secret** and belong in each overlay's `api.env` ConfigMap. The limiter
(`biosim_server/common/ratelimit.py`) is **per-pod, not global** -- there is no Redis or
shared cache in this stack, so each pod enforces the configured number independently.
`kustomize/base/api.yaml` declares 3 replicas, but every deployed overlay (`biosim-gke`,
`biosim-rke`, `biosim-local`) overrides `api` to **1** (`overlays/<cluster>/kustomization.yaml`
→ `replicas:`), so today each configured value **is** the cluster-wide ceiling. If an overlay
runs `N` replicas, the effective ceiling becomes up to `N` times the value when traffic
distributes evenly; to target a global ceiling `G`, configure `G / N`.

| Variable | Default | Purpose |
| --- | --- | --- |
| `RATE_LIMIT_ENABLED` | `true` | Kill-switch. Set `false` to disable rate limiting entirely without a code change -- an incident lever, mirroring `AUTH_REQUIRED`. |
| `RATE_LIMIT_WINDOW_SECONDS` | `60` | Fixed-window size in seconds. |
| `RATE_LIMIT_AUTHENTICATED_PER_WINDOW` | `30` | Per-pod requests per window for a caller identified by a verified token's `sub`. |
| `RATE_LIMIT_ANONYMOUS_PER_WINDOW` | `5` | Per-pod requests per window for a caller identified only by client IP. |
| `RATE_LIMIT_PASSWORD_RESET_PER_WINDOW` | `5` | Per-pod requests per **password-reset** window, keyed by `(issuer, subject)`. Deliberately separate policy from the workflow ceilings so operators can tune a sensitive account action without changing simulation throughput. |
| `RATE_LIMIT_PASSWORD_RESET_WINDOW_SECONDS` | `300` | Fixed-window size for the password-reset budget. |
| `RATE_LIMIT_PAGE_PER_WINDOW` | `60` | Per-pod requests per page window for the two public page aggregations, keyed by client IP. More generous than a workflow start because browsing is the ordinary reading path — it still bounds the 3-4-call upstream fan-out. |
| `RATE_LIMIT_PAGE_WINDOW_SECONDS` | `60` | Fixed-window size for the page-aggregation budget. |
| `RATE_LIMIT_LEGACY_PER_WINDOW` | `60` | Provisional shared legacy proxy budget per client IP per process; strictly positive. |
| `RATE_LIMIT_LEGACY_WINDOW_SECONDS` | `60` | Independent legacy fixed-window size in seconds; strictly positive. |
| `RATE_LIMIT_SIMULATORS_PER_WINDOW` | `300` | Per-pod requests per window for the owned simulator registry reads (`/simulators/*`, `/ontologies/*`), keyed by client IP with no user dependency. Sized for a class behind one NAT address; see "Why 300" below. |
| `RATE_LIMIT_SIMULATORS_WINDOW_SECONDS` | `60` | Fixed-window size for the simulators-read budget; strictly positive. |
| `RATE_LIMIT_PRECHECK_PER_WINDOW` | `20` | Per-pod requests per window for `GET /verify/runs/precheck`, keyed by client IP with no user dependency. One precheck can need up to 20 upstream requests (10 run records + 10 metadata), so the ceiling bounds that amplifier separately from the registry reads; `PRECHECK_UPSTREAM_MAX_CONCURRENT` bounds how many run at once. |
| `RATE_LIMIT_PRECHECK_WINDOW_SECONDS` | `60` | Fixed-window size for the precheck budget; strictly positive. |

Protects `POST /verify/omex`, `POST /verify/runs`, and `POST /simulations/run` -- the three
endpoints that start a Temporal workflow. All three share ONE budget per caller identity, not
three separate ones.

`POST /compatibility/check` stays unauthenticated (run wizard) but is rate-limited with a
**separate** `compat:` bucket so it cannot starve workflow starts. `archive_url` is restricted
to http/https hosts that resolve to public addresses (SSRF).

`POST /api/v1/me/password-reset` has its own `password-reset:` bucket with its own
ceiling/window (`RATE_LIMIT_PASSWORD_RESET_*`) and a `(issuer, subject)` key, so it can
neither consume nor be consumed by workflow starts, and a same-named subject from a second
trusted issuer cannot burn another principal's quota before the route's issuer eligibility
check rejects it. Quota is charged before eligibility, so a denied principal cannot hammer
the 403 branch unbounded.

`GET /projects/{id}/page` and `GET /runs/{id}/page` share ONE `pages:` bucket keyed on
client IP alone (`page_rate_limit`), with their own ceiling/window (`RATE_LIMIT_PAGE_*`).
Keying on IP even when a bearer token is presented is deliberate: those routes are public
by design, so a caller must not be able to raise the ceiling or reset an exhausted bucket
by rotating tokens. A denied request never reaches upstream.

The owned simulator reads (`/simulators/*`, `/ontologies/*`) share ONE `simulators:` budget
and `GET /verify/runs/precheck` has its own `precheck:` budget, both keyed only by client IP
using `simulators_rate_limit` / `precheck_rate_limit`. Neither route resolves an identity, so
a stale or invalid bearer token never 401s a public read and token rotation never resets an
exhausted bucket. The budgets are independent of pages, legacy, workflow starts, compatibility
checks and password resets, and are process-local exactly like every other bucket here:
replicas multiply the allowance, restarts reset it, and fixed windows allow bursts at
boundaries.

**Why 300 for the simulator reads (issue #169, decided 2026-12-29; it was 120).** The key stays the
client IP, because these routes resolve no identity, so everyone behind one NAT address shares a
budget. The browser makes these calls itself: a first list view costs up to 3 (list, EDAM, SBO) and
each detail view 2 more (detail, version list), since the ontologies are kept for the session. A class
of 30 opening the list and three simulators in the same minute is therefore 90 + 180 = **270**
requests, which 120 refused and 300 allows.

The limit used to be what protected the registry, because every detail request went upstream. The
caches and `SIMULATORS_UPSTREAM_MAX_CONCURRENT` do that now, whatever the number of clients. What the
limit still bounds is the cost of one address to this process: a cached answer is serialized again for
every request, measured at 2.5 ms (vcell detail with tests), 7 ms (registry list) and 14 ms (vcell's
1.2 MB version list) of event-loop time on a developer laptop. At 300 a minute the worst case is about
4 s of every 60 s, or 7% of the loop; at 1000 it would be 23%. Cache the serialized body before raising
it much further.

**What is still possible:** a caller sending a *different* made-up ID each time misses the 404 cache
every time, so one address can cause up to 300 upstream calls a minute (it was 120). Each is a ~100-byte
404, not a 1.2 MB list, and at most 10 run at once.

The six transparent legacy runs proxy operations (`/runs/summary`, `/runs/{id}` GET/PATCH/
DELETE, `/runs/{id}/download`, `/runs/{id}/validate`) share ONE `legacy:` budget keyed
only by client IP, using `legacy_rate_limit`. Caller credentials remain opaque to Platform
and are forwarded for upstream authorization; token rotation never restores quota.
The budget is independent of pages, workflow starts, compatibility checks and password
resets. Each admitted request costs one unit even if later proxy work fails; range/resume
requests count separately. A rejected request returns local **429 + Retry-After** before
reading the PATCH body, claiming a download slot or sending upstream traffic. Active
downloads continue. The independent download concurrency cap still returns **503**, and
an admitted request may relay an upstream **429** and its Retry-After unchanged.

If proxy and owned page/summary traffic share an egress IP and upstream throttling is
IP-based, proxy abuse can impair those owned endpoints too. Separate pools, the 20 MiB
PATCH cap, `UPSTREAM_MAX_RESPONSE_BYTES`, and `LEGACY_DOWNLOAD_MAX_CONCURRENT` do not bound
request rate or isolate upstream IP reputation. This limiter reduces that risk without
guaranteeing upstream availability; deployment egress and upstream policy need operational
verification. The 60 requests/60 seconds defaults are provisional, independently tunable
via `RATE_LIMIT_LEGACY_*`, not a measured upstream capacity. Shared NAT users share quota.
Counters are process-local: replicas/workers multiply the possible allowance, restarts
reset it, and fixed windows allow bursts at boundaries. Distributed abuse remains possible.

Observe local 429s in request/access logs and limiter warnings, alongside upstream
429/5xx/timeouts and owned page/summary failures. Denials never enter `proxy_run`, so its
transfer log does not record them. Avoid logging credentials, raw identity keys or query
strings. Prefer tuning the legacy settings over `RATE_LIMIT_ENABLED=false`, which disables
all budgets and is not a legacy-only rollback.

**Failure mode on exhaustion:** `429 Too Many Requests` with a `Retry-After` header naming
the number of seconds until the current window rolls over.

Anonymous callers are keyed on client IP. `X-Forwarded-For` is trusted only when
the ASGI peer is a private/loopback/link-local address (the ingress → `api`
Service hop). A caller who reaches the process directly cannot spoof the quota
by sending `X-Forwarded-For`. **REQUIRES EXTERNAL ACTION:** confirm the
cluster's ingress-nginx ConfigMap has not set `use-forwarded-headers: "true"`
(the default is `false`, which generates `X-Forwarded-For` from the TCP peer
and does not pass through a client-supplied copy). This repo's Ingress objects
do not override that.

## Testing

- **Framework:** pytest with pytest-asyncio
- **MongoDB:** testcontainers for integration tests
- **Temporal:** In-memory test client/worker
- **Fixtures:** `tests/fixtures/` for mocks and test data

```bash
# Run specific test
pytest tests/biosim_verify/test_hdf5_compare.py -v

# Run with specific marker
pytest -m "not integration"
```

## Deploy

**`biosim-gke` is GitOps-managed by Flux CD — merging a commit is the deploy.**
Flux watches this repo's `main` and reconciles `kustomize/overlays/biosim-gke`
into the cluster, so `kubectl apply` there is wrong: it would be reverted on the
next reconcile. Flux's own config lives in `UCHHPC/k8s-config` under
`gke/fluxcd/` (that repo's README covers install and day-2 operations).

The other overlays (`biosim-rke`, `biosim-local`) are **not** under Flux and are
still applied by hand.

> **Never merge an overlay bump before the image is published.** `api` uses
> `strategy: Recreate` at one replica, so pointing the overlay at a tag that
> doesn't exist in GHCR tears down the running pod and takes the API down —
> there is no old pod left serving. (`frontend` is a RollingUpdate at 2
> replicas and degrades gracefully by comparison.) A release build that fails
> its GHCR push leaves the git tag and the GitHub Release in place, so neither
> is proof the image exists — check the release run's job conclusion.

> **Workflow-restructuring releases require a worker drain, unless the new step
> is behind `workflow.patched`.** A release that changes the activity sequence
> inside a Temporal workflow (e.g. PR #52, which split the monolithic
> `submit_biosim_simulation_run_activity` into separate submit + poll activities
> inside `OmexSimWorkflow`) will hit `NonDeterministicWorkflowError` if a new
> worker replays an in-flight workflow whose history was recorded against the
> old code. Drain in-flight workflows (wait for them to complete, or
> `tctl workflow terminate`) BEFORE rolling out the new `platform-worker` image.
> The `platform-api` image is safe to deploy at any time — its only Temporal
> contract is `start_workflow` / `query_workflow`. See
> `docs/workflows-architecture.md` → "Deploy considerations" for the full
> rationale.
>
> Under Flux this needs an extra step, since merging the overlay bump would
> otherwise roll the worker immediately: `flux suspend kustomization
> platform-biosim-gke` before merging, drain, then `flux resume`.
>
> **Exception: a new step added behind `workflow.patched("<id>")` needs no
> drain**, provided replay tests run the new code over a history recorded by
> the pre-patch class of *every* patched workflow, and over a committed golden
> history recorded with the patch (see `tests/biosim_verify/test_save_report_replay.py`
> and `tests/fixtures/retention_history/`). The golden history is what catches a
> renamed patch ID or activity, or a moved call: a pre-patch history replays the
> same under any ID. Such a history replays without the step, and an execution in
> flight during the deploy runs the step when it reaches it. The worker runs `strategy: Recreate`
> (`kustomize/base/worker.yaml`), so old and new workers never run side by side.
> A change that alters or removes an existing step still needs the drain.
>
> **Rollback is not covered.** Once an execution has run the patched step, an
> older worker replaying its history meets an activity it does not schedule and
> fails as non-deterministic. Roll forward, or drain before reverting.
>
> **Active patches:** `save-verification-report-v1` (the report save in
> `RunsVerifyWorkflow` and `OmexVerifyWorkflow`). To retire a patch, first
> replace `workflow.patched` with `workflow.deprecate_patch` once every execution
> recorded before the patch has closed and aged out of retention; delete the call
> in a later release.

<!-- -->

> **Do not roll the `api` Deployment during an Auth0 outage.** The JWKS cache is
> per-process and in-memory. A running pod serves cached signing keys for up to 24 hours
> after the identity provider becomes unreachable, so an Auth0 incident is usually
> invisible to users. A restarted pod starts with an empty cache and returns
> `503 Authentication temporarily unavailable` on every authenticated request until Auth0
> is reachable again. `strategy: Recreate` (kustomize/base/api.yaml) means a rollout
> terminates the old pod first, so this is not recoverable mid-rollout. Under Flux,
> merging a `biosim-gke` overlay bump is itself a rollout, so hold deploy PRs too.
>
> **The exception:** if you are told an Auth0 signing key has been **compromised**, roll the
> pods immediately. A restart is the only way to purge a revoked key from the stale cache
> before the 24-hour bound expires.

Release steps (run from repo root unless noted). **Two PRs, in this order** —
the release and the deploy are no longer one commit:

1. **Release PR — bump the version only.** The script updates `version.py`,
   `pyproject.toml`, and the `uv.lock` entry, then commits and tags:
   ```bash
   bash backend/scripts/bump-backend.sh patch      # or minor|major|X.Y.Z
   ```
   It tags the **branch** commit, so delete that tag (`git tag -d
   backend-vX.Y.Z`) and re-tag the merge commit on `main` in the next step.
   Open the PR with just the version files; leave the overlays alone for now.
2. **Tag `main` and push** once the PR is merged:
   ```bash
   git tag backend-vX.Y.Z <merge-commit-sha>
   git push origin backend-vX.Y.Z
   ```

   The `release` workflow (`.github/workflows/release.yaml`) builds + pushes
   `platform-{api,worker}:backend-X.Y.Z` to GHCR (**amd64-only**) and cuts a
   GitHub Release. A `plan` job first checks the tag matches `version.py`.

   > **arm64 / `biosim-local`:** CI publishes amd64 only. If you need an arm64
   > layer at `backend-X.Y.Z` (e.g. for the `biosim-local` overlay on Apple
   > silicon), build it locally instead: `bash kustomize/scripts/build_and_push.sh backend X.Y.Z`
   > (multi-arch). Or keep `biosim-local` pinned to an older multi-arch tag.
3. **Verify the images published.** The job conclusion is the gate:
   ```bash
   gh run list --workflow release.yaml --limit 1
   ```
   The GHCR packages are private, so an anonymous manifest check returns 403
   for published and missing tags alike and proves nothing.
4. **Verify the rendered configuration before deploying.** `strategy: Recreate`
   (`kustomize/base/api.yaml`) terminates the old `api` pod before starting the new one, so
   a bad ConfigMap is a full API outage from the moment Flux reconciles the deploy commit
   (`biosim-gke`) or `kubectl apply` returns (hand-applied overlays) — there is no
   rolling-update safety margin. Since P0 #5 an incomplete Auth0 configuration also makes
   the pod refuse to start, which is the intended behaviour but is not something to discover
   in production.

   Run the checklist in `kustomize/README-config.md` → "Before you apply", or at minimum:

   ```bash
   kubectl kustomize kustomize/overlays/<cluster> \
     | grep -E 'AUTH0_DOMAIN|AUTH0_AUDIENCE|AUTH_REQUIRED'
   ```

   Confirm both Auth0 values are present, that `AUTH0_DOMAIN` is a bare hostname with no
   scheme or trailing slash, and that `AUTH_REQUIRED` is absent or `true` for any
   production-tier cluster.
5. **Deploy PR — bump `newTag: backend-X.Y.Z`** in each overlay you're
   deploying:
   - `kustomize/overlays/biosim-gke/kustomization.yaml` — **merging is the
     deploy**; Flux applies it within a minute
   - `kustomize/overlays/biosim-rke/kustomization.yaml` — apply by hand
   - `kustomize/overlays/biosim-local/kustomization.yaml` — apply by hand

   Edit the `newTag` lines directly; `kustomize edit set image` reorders the
   whole block and adds redundant `newName` entries.
6. **Verify.** For biosim-gke:
   ```bash
   export KUBECONFIG=<path-to-kubeconfig>
   flux get kustomizations -A                              # READY=True at the new revision
   kubectl -n biosim-gke rollout status deploy/api
   curl -s https://api.biosim.biosimulations.org/version
   ```
   To skip the poll interval: `flux reconcile kustomization platform-biosim-gke --with-source`.

   For the hand-applied overlays:
   ```bash
   export KUBECONFIG=<path-to-kubeconfig>
   kubectl kustomize kustomize/overlays/biosim-rke | kubectl apply -f -
   kubectl get pods -n biosim-rke
   ```

7. **Verify authentication end to end** (required after any deploy that touches auth
   configuration, and after any change to the Auth0 tenant or its Post-Login Action):

   ```bash
   # a. The startup gate passed
   kubectl logs -n <namespace> deploy/api | grep 'Auth0 configuration validated'

   # b. An invalid token is a 401 -- not a 500, not a 503
   curl -s -o /dev/null -w '%{http_code}\n' \
     -H 'Authorization: Bearer not-a-jwt' https://<API_HOST>/api/v1/me

   # c. A known-roled user's token still carries the roles claim.
   #    Full procedure, including how to obtain the token: auth0/README.md
   #    -> "Smoke check". This is the check that catches a Post-Login Action
   #    that was deleted, disabled, unbound from the Login flow, or deployed
   #    to the wrong tenant -- none of which produce any other symptom until
   #    a user reports a 403.
   curl -s -H "Authorization: Bearer <TOKEN>" https://<API_HOST>/api/v1/me

   # d. No pod is warning about the roles claim
   kubectl logs -n <namespace> deploy/api --since=10m | grep -i 'roles claim'
   #    expect: no output
   ```

   Also confirm no `AUTH_REQUIRED=false` reached a production overlay:

   ```bash
   grep -rn 'AUTH_REQUIRED' kustomize/config/
   ```

**Rollback (biosim-gke):** revert the deploy commit on `main`. Flux restores the
previous state on the next reconcile. For an urgent hand-patch, `flux suspend
kustomization platform-biosim-gke` first — anything applied by hand while it is
running gets reverted, and anything applied while suspended gets reverted at
`flux resume` unless it is also committed.

### Auth0 tenant decision (TODO #6)

**Decision:** <RATIFY the dev tenant | MIGRATE to a production tenant>
**Date:** `<YYYY-MM-DD>`
**Decided by:** `<name>`

**Tenant:** `<AUTH0_DOMAIN>`
**Audience:** `<AUTH0_AUDIENCE>`
**Claim namespaces:** `https://api.biosimulations.org/roles`, `.../email`
(tenant-independent; must match `auth0/actions/post-login.js`)

**Rationale:** `<why>`

<If ratifying, also record:>

- Accepted rate-limit ceiling: <value, from the Auth0 dashboard's tenant settings>
- Accepted consequence: the `dev-` prefix appears in the issuer and in user-visible
  login URLs.
- Revisit trigger: <e.g. "before public launch", "at N registered users">

<If migrating, also record:>

- Cutover date: `<YYYY-MM-DD>`
- Old tenant retained until: `<YYYY-MM-DD>`
- Applications re-created: SPA client id `<CLIENT_ID>`, M2M for the Action,
  M2M for the Management API (TODO #23) if enabled.

## Important Notes

1. **Temporal Required** - Workers need a running Temporal server at `localhost:7233`
2. **MongoDB Required** - Database must be running for most operations
3. **GCS Credentials** - Set `STORAGE_GCS_CREDENTIALS_FILE` for cloud storage
4. **PyCharm Debug Issue** - See `README.md` for uvloop debugging workaround
5. **Version Source of Truth** - `backend/biosim_server/version.py`

## External Services

- **biosimulations.org API** - Submit and poll simulation jobs
- **simdata.api.biosimulations.org** - Retrieve HDF5 simulation outputs
- **api.biosimulators.org** - Get simulator version info
- **Google Cloud Storage** - OMEX file storage
