"""GET /verification_ids marks each row with whether its report is stored.

Real Mongo for the ledger and the report store; the failure cases swap in a
store whose lookup raises or hangs. The flag is a hint, so none of them may
fail the listing.
"""

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from biosim_server.api.main import app
from biosim_server.biosim_verify.database import VerificationDatabaseServiceMongo
from biosim_server.biosim_verify.report_store import VerificationReportStore
from biosim_server.common.auth import get_current_user, get_optional_user
from tests.api.test_main import _make_verify_output, _temporal_with_describe

pytestmark = pytest.mark.asyncio

STORED = "omex-verification-stored"
NOT_STORED = "omex-verification-not-stored"
RECOVERABLE = "omex-verification-recoverable"


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AsyncClient]:
    # Anonymous caller: ownerless rows only, which is all these tests insert
    app.dependency_overrides.pop(get_current_user, None)
    app.dependency_overrides.pop(get_optional_user, None)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def _insert_ledger_rows(ledger: VerificationDatabaseServiceMongo) -> None:
    await ledger._collection.insert_many([
        {"workflow_id": STORED, "verify_type": "omex", "created": datetime(2026, 12, 12), "owner_sub": None,
         "status": "COMPLETED"},
        {"workflow_id": NOT_STORED, "verify_type": "omex", "created": datetime(2026, 10, 22), "owner_sub": None,
         "status": "COMPLETED"},
    ])


def _flags(body: dict[str, Any]) -> dict[str, Any]:
    return {v["workflow_id"]: v["report_stored"] for v in body["verifications"]}


async def test_each_row_says_whether_its_report_is_stored(
    client: AsyncClient,
    verification_database_service_mongo: VerificationDatabaseServiceMongo,
    verification_report_store_mongo: VerificationReportStore,
) -> None:
    await _insert_ledger_rows(verification_database_service_mongo)
    assert await verification_report_store_mongo.save(_make_verify_output(STORED, owner_sub=None)) is True

    response = await client.get("/verification_ids")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["verification_ids"] == [STORED, NOT_STORED]
    assert _flags(body) == {STORED: True, NOT_STORED: False}


async def test_an_unsaved_completed_run_is_still_recoverable(
    client: AsyncClient,
    verification_database_service_mongo: VerificationDatabaseServiceMongo,
    verification_report_store_mongo: VerificationReportStore,
) -> None:
    """false with a terminal status is not expiry: while Temporal still has the run, the GET
    serves its results and the catch-up save makes the next page say it is stored."""
    await verification_database_service_mongo._collection.insert_one(
        {"workflow_id": RECOVERABLE, "verify_type": "omex", "created": datetime(2026, 12, 14),
         "owner_sub": None, "status": "COMPLETED"},
    )

    listed = await client.get("/verification_ids")
    assert listed.status_code == 200, listed.text
    assert _flags(listed.json()) == {RECOVERABLE: False}

    temporal = _temporal_with_describe(query_result=_make_verify_output(RECOVERABLE, owner_sub=None))
    with patch("biosim_server.api.main.get_temporal_client", return_value=temporal):
        served = await client.get(f"/verify/{RECOVERABLE}")
    assert served.status_code == 200, served.text
    assert served.json()["workflow_status"] == "COMPLETED"

    relisted = await client.get("/verification_ids")
    assert relisted.status_code == 200, relisted.text
    assert _flags(relisted.json()) == {RECOVERABLE: True}


async def test_without_a_store_the_flag_is_unknown(
    client: AsyncClient,
    verification_database_service_mongo: VerificationDatabaseServiceMongo,
) -> None:
    await _insert_ledger_rows(verification_database_service_mongo)
    with patch("biosim_server.api.main.get_verification_report_store", return_value=None):
        response = await client.get("/verification_ids")
    assert response.status_code == 200, response.text
    # null, not false: no store is not evidence that a report is missing
    assert _flags(response.json()) == {STORED: None, NOT_STORED: None}


async def test_a_failing_store_leaves_the_flag_unknown_and_the_listing_up(
    client: AsyncClient,
    verification_database_service_mongo: VerificationDatabaseServiceMongo,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await _insert_ledger_rows(verification_database_service_mongo)
    store = AsyncMock()
    store.stored_workflow_ids = AsyncMock(side_effect=RuntimeError(f"connection refused for {STORED}"))
    with patch("biosim_server.api.main.get_verification_report_store", return_value=store):
        response = await client.get("/verification_ids")
    assert response.status_code == 200, response.text
    assert _flags(response.json()) == {STORED: None, NOT_STORED: None}
    # The listing's logs name no workflow ID, even through an exception message
    assert STORED not in caplog.text


async def test_a_hanging_store_is_cut_off(
    client: AsyncClient,
    verification_database_service_mongo: VerificationDatabaseServiceMongo,
) -> None:
    await _insert_ledger_rows(verification_database_service_mongo)

    async def never_answers(_: list[str]) -> set[str]:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    store = AsyncMock()
    store.stored_workflow_ids = never_answers
    with (
        patch("biosim_server.api.main.get_verification_report_store", return_value=store),
        patch("biosim_server.api.main._STORE_CALL_TIMEOUT_SECONDS", 0.05),
    ):
        response = await asyncio.wait_for(client.get("/verification_ids"), timeout=5)
    assert response.status_code == 200, response.text
    assert _flags(response.json()) == {STORED: None, NOT_STORED: None}


async def test_an_empty_page_does_not_ask_the_store(
    client: AsyncClient,
    verification_database_service_mongo: VerificationDatabaseServiceMongo,
) -> None:
    store = AsyncMock()
    with patch("biosim_server.api.main.get_verification_report_store", return_value=store):
        response = await client.get("/verification_ids")
    assert response.status_code == 200, response.text
    assert response.json()["verifications"] == []
    store.stored_workflow_ids.assert_not_awaited()
