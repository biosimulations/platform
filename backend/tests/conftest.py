import os

# #20: the /api/v1/demo/* RBAC router is gated behind ENABLE_RBAC_DEMO (default
# off). The demo and Keycloak integration suites need it mounted, so enable it
# here -- BEFORE any biosim_server import constructs the lru_cached Settings and
# before biosim_server.api.main builds `app` and reads the flag.
os.environ.setdefault("ENABLE_RBAC_DEMO", "true")

from typing import Iterator

import pytest  # noqa: F401
import pytest_asyncio  # noqa: F401
from _pytest.config.argparsing import Parser

from biosim_server.biosim_verify import precheck as precheck_module
from biosim_server.common.auth import auth0_management as auth0_management_module
from biosim_server.common.ratelimit import _reset_rate_limit_state

from tests.fixtures.biosim_fixtures import (  # noqa: F401
    biosim_service_mock,
    biosim_service_rest
)
from tests.fixtures.database_fixtures import (  # noqa: F401
    mongodb_container,
    mongo_test_client,
    mongo_test_database,
    mongo_test_collection,
    database_service_mongo,
    omex_database_service_mongo,
    simulation_run_database_service_mongo,
    project_database_service_mongo,
    project_search_service_mongo,
    verification_database_service_mongo,
    verification_report_store_mongo,
)
from tests.fixtures.gcs_fixtures import (  # noqa: F401
    file_service_gcs,
    file_service_local,
    file_service_gcs_test_base_path,
    gcs_token
)
from tests.fixtures.temporal_fixtures import (  # noqa: F401
    temporal_env,
    temporal_client,
    temporal_verify_worker
)
from tests.fixtures.workflow_fixtures import (  # noqa: F401
    omex_verify_workflow_id,
    omex_verify_workflow_input,
    omex_verify_workflow_output,
    omex_verify_workflow_output_file,
    runs_verify_workflow_id,
    runs_verify_workflow_input,
    runs_verify_workflow_output,
    runs_verify_workflow_output_file,
    compare_settings,
    omex_test_file,
    hdf5_json_test_file,
    temp_test_data_dir,
    simulator_version_tellurium,
    simulator_version_copasi,
    fixture_data_dir
)
from tests.fixtures.slurm_fixtures import (  # noqa: F401
    slurm_service,
    ssh_service,
    slurm_template_hello,
)
from tests.fixtures.auth_fixtures import (  # noqa: F401
    authenticated_user,
)

# Fixtures for Keycloak integration tests: a Keycloak container, a test realm,
# and clients/tokens for testing authentication and authorization.
from tests.fixtures.keycloak.container import (  # noqa: F401
    keycloak_container,
    keycloak_realm,
)
from tests.fixtures.keycloak.client import (  # noqa: F401
    keycloak_auth_settings,
    keycloak_async_client,
    alice_token,
    bob_token,
    charlie_token,
    alice_token_namespaced_email,
    alice_token_no_email_claim,
)


@pytest.fixture(autouse=True)
def _reset_auth0_management_state_between_tests() -> Iterator[None]:
    """
    Session-wide isolation for the Auth0 token/Management client state.

    common/auth/auth0_management.py keeps process-scoped state: one pooled
    httpx.AsyncClient, a cached M2M token, a failed-refresh cooldown, and a
    refresh lock. Tests swap in an httpx.MockTransport per test, so a client
    cached by an earlier test would serve a later test's requests with the wrong
    transport, and a lock bound to an already-closed event loop would raise
    ``is bound to a different event loop``. Mirrors this file's rate-limit reset.
    """
    auth0_management_module._reset_management_state()
    yield
    auth0_management_module._reset_management_state()


@pytest.fixture(autouse=True)
def _reset_ratelimit_buckets_between_tests() -> Iterator[None]:
    """
    Session-wide isolation for the in-process rate limiter.

    common/ratelimit.py keeps its counters in a module-level dict, keyed by
    caller identity. Every test that drives a rate-limited endpoint
    through TestClient (e.g. /simulations/run, /verify/omex, /verify/runs,
    /compatibility/check) does so as the same anonymous "testclient" IP
    identity -- without a reset, those counters accumulate across the whole
    test session and an unrelated later test can trip the real 429 once the
    default anonymous_per_window quota is exhausted.
    """
    _reset_rate_limit_state()
    yield
    _reset_rate_limit_state()


@pytest.fixture(autouse=True)
def _reset_precheck_upstream_state_between_tests() -> Iterator[None]:
    """
    Session-wide isolation for the run-precheck caches and upstream slots.

    biosim_verify/precheck.py remembers finished runs for the whole process, and
    the tests reuse run IDs such as "r1", so one test's run would answer another's.
    """
    precheck_module._reset_upstream_state()
    yield
    precheck_module._reset_upstream_state()


# Add the --workflow-environment option
def pytest_addoption(parser: Parser) -> None:
    parser.addoption(
        "--workflow-environment",
        action="store",
        default="local",
        help="Specify the workflow environment"
    )

# If you need to redefine or extend any fixtures, you can do so here.
