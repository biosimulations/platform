"""Tests for the report codec and the write-once report store.

The codec tests are pure functions over in-memory bytes and pin the properties
the store depends on: determinism, integrity, and lossless handling of the
values a real report contains (NaN, infinities, non-ASCII text, dataset keys
with dots and dollars).

The store tests at the end run against a real MongoDB through the
``verification_report_store_mongo`` fixture. They cover the write-once
contract (a first save succeeds, a second returns ``False`` and leaves the
original readable, two in-flight saves leave exactly one report, a save rejected
by any other unique index raises) and the two storage paths: small reports inline
in the document, large ones in GridFS.
"""

import asyncio
import gzip
import hashlib
import json
import math
import pytest
import pytest_asyncio
from collections.abc import AsyncGenerator
from typing import Any

from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorCollection
from pymongo.errors import DuplicateKeyError
from biosim_server.biosim_verify import ComparisonStatistics
from biosim_server.biosim_verify.report_store import (
    GRIDFS_BUCKET,
    ReportCorrupt,
    REPORT_ENCODING,
    VerificationReportStore,
    decode_report,
    encode_report,
)
from biosim_server.biosim_verify.models import (
    CompareSettings,
    GenerateStatisticsActivityOutput,
    VerifyWorkflowOutput,
    VerifyWorkflowStatus,
)
from biosim_server.config import get_settings


# Fixtures
@pytest.fixture
def verify_workflow_output() -> VerifyWorkflowOutput:
    """Fixture for a VerifyWorkflowOutput object."""
    return VerifyWorkflowOutput(
        workflow_id="test_workflow_id",
        compare_settings=CompareSettings(
            user_description="",
            include_outputs=True,
            rel_tol=1e-6,
            abs_tol_min=1e-9,
            abs_tol_scale=1.0,
        ),
        workflow_status=VerifyWorkflowStatus.COMPLETED,
        timestamp="2026-11-11T00:00:00Z",
    )


# Tests
def test_nan_and_infinity_round_trip(
    verify_workflow_output: VerifyWorkflowOutput,
) -> None:
    """Test that NaN and infinity round trip correctly."""
    score = [float("nan"), float("inf"), float("-inf")]
    stats = ComparisonStatistics(
        dataset_name="dataset",
        simulator_version_i="amici:1.0",
        simulator_version_j="copasi:1.0",
        var_names=["x", "y", "z"],
        score=score,
    )
    verify_workflow_output.workflow_results = GenerateStatisticsActivityOutput(
        sims_run_info=[],
        comparison_statistics={"dataset": [[stats]]},
    )
    compressed, _length, sha256 = encode_report(verify_workflow_output)
    decoded = decode_report(compressed, sha256)
    assert decoded.workflow_results is not None
    back = decoded.workflow_results.comparison_statistics["dataset"][0][0].score
    assert back is not None
    # NaN is never equal to itself, so compare with math rather than ==
    assert math.isnan(back[0])
    assert math.isinf(back[1]) and back[1] > 0
    assert math.isinf(back[2]) and back[2] < 0


def test_encode_report(verify_workflow_output: VerifyWorkflowOutput) -> None:
    """Test that the report is encoded correctly."""
    # non-ASCII forces len(str) != len(bytes); without it the length
    # assertion cannot distinguish the two
    verify_workflow_output.compare_settings.user_description = "café ✓"
    compressed, length, sha256 = encode_report(verify_workflow_output)
    raw = gzip.decompress(compressed)
    assert raw.decode("utf-8").startswith("{")
    assert length == len(raw)
    assert len(sha256) == 64
    assert sha256 == hashlib.sha256(raw).hexdigest()


def test_encode_report_is_repeatable(
    verify_workflow_output: VerifyWorkflowOutput,
) -> None:
    """The same report compresses to the same bytes."""
    (
        first,
        _length,
        _sha256,
    ) = encode_report(verify_workflow_output)
    second, _second_length, _second_sha256 = encode_report(verify_workflow_output)
    # Pins gzip.compress(mtime=0): without it the header carries the clock
    assert first[4:8] == b"\x00\x00\x00\x00"
    assert second[4:8] == b"\x00\x00\x00\x00"
    assert first == second



def test_report_encoding_names_this_format() -> None:
    """New reports are written as json-gzip-v1."""
    # Moving this on is allowed only together with a decoder for the new tag;
    # test_a_json_gzip_v1_report_stays_readable then guards the old one.
    assert REPORT_ENCODING == "json-gzip-v1"


def test_decode_report(verify_workflow_output: VerifyWorkflowOutput) -> None:
    """Test that the report is decoded correctly."""
    stats = ComparisonStatistics(
        dataset_name="dataset",
        simulator_version_i="amici:1.0",
        simulator_version_j="copasi:1.0",
        var_names=["x", "y", "z"],
        score=[1.0, 2.0, 3.0],
    )
    verify_workflow_output.workflow_results = GenerateStatisticsActivityOutput(
        sims_run_info=[],
        comparison_statistics={"dataset": [[stats]]},
    )
    compressed, _length, sha256 = encode_report(verify_workflow_output)
    decoded = decode_report(compressed, sha256)
    assert decoded == verify_workflow_output


def test_decode_report_decompression_failure() -> None:
    """Test that the report is rejected if the decompression fails."""
    with pytest.raises(ReportCorrupt, match="Decompression failed"):
        decode_report(b"bad_gzip", "unused-sha256")


def test_decode_report_json_decode_failure() -> None:
    """Test that the report is rejected if the JSON decode fails."""
    raw = b"\xff"
    compressed = gzip.compress(raw)
    # A real digest, so the failure is the decode and not the hash check
    valid_hash = hashlib.sha256(raw).hexdigest()
    with pytest.raises(ReportCorrupt, match="JSON decoding failed"):
        decode_report(compressed, valid_hash)


def test_decode_report_json_validation_failure() -> None:
    """Test that the report is rejected if the JSON validation fails."""
    raw = b"{}"
    compressed = gzip.compress(raw)
    valid_hash = hashlib.sha256(raw).hexdigest()
    with pytest.raises(ReportCorrupt, match="JSON validation failed"):
        decode_report(compressed, valid_hash)


def test_decode_report_rejects_mismatched_hash(
    verify_workflow_output: VerifyWorkflowOutput,
) -> None:
    """Test that the report is rejected if the hash is mismatched."""
    compressed, _length, _sha256 = encode_report(verify_workflow_output)
    with pytest.raises(ReportCorrupt) as excinfo:
        decode_report(compressed, "wrong-hash")
    assert excinfo.value.args[0] == "SHA-256 mismatch"


def test_decode_report_rejects_a_flipped_byte(
    verify_workflow_output: VerifyWorkflowOutput,
) -> None:
    """A corrupted gzip blob is rejected as a decompression failure."""
    compressed, _length, sha256 = encode_report(verify_workflow_output)
    flipped = bytearray(compressed)
    # Middle byte: gzip's CRC and length trailer live at the end
    flipped[len(flipped) // 2] ^= 0xFF
    with pytest.raises(ReportCorrupt, match="Decompression failed"):
        decode_report(bytes(flipped), sha256)


def test_decode_report_rejects_a_truncated_gzip(
    verify_workflow_output: VerifyWorkflowOutput,
) -> None:
    """A truncated gzip blob raises ReportCorrupt, not EOFError.

    gzip.decompress raises EOFError for a stream that ends before its
    end-of-stream marker, which is a different exception from the
    ``gzip.BadGzipFile`` the bad-gzip and flipped-byte tests reach (BadGzipFile
    subclasses OSError). The broad ``except Exception`` in decode_report is what
    turns the EOFError into ReportCorrupt, so this test stops someone narrowing
    that except to OSError later. An escaped EOFError would not be a 500: it
    would fall into ``_read_stored_report``'s broad handler and be classed as
    UNAVAILABLE, answering the outage 503 with Retry-After for a report that is
    permanently damaged -- which is why the broad except here matters.
    """
    compressed, _length, sha256 = encode_report(verify_workflow_output)
    truncated = compressed[:len(compressed) // 2]
    with pytest.raises(ReportCorrupt, match="Decompression failed") as excinfo:
        decode_report(truncated, sha256)
    # Prove the underlying failure really was the EOF path, not a zlib error.
    assert isinstance(excinfo.value.__cause__, EOFError)


def test_dataset_key_with_dot_and_dollar_round_trips(
    verify_workflow_output: VerifyWorkflowOutput,
) -> None:
    """Dataset keys keep '.' and '$' through round trip."""
    # Real SED-ML dataset names are paths like this; MongoDB would reject them
    # as document keys, which is why the report is stored as an opaque blob.
    dataset_key = "report.sedml/$time"
    stats = ComparisonStatistics(
        dataset_name=dataset_key,
        simulator_version_i="amici:1.0",
        simulator_version_j="copasi:1.0",
        var_names=["x"],
        score=[1.0],
    )
    verify_workflow_output.workflow_results = GenerateStatisticsActivityOutput(
        sims_run_info=[],
        comparison_statistics={dataset_key: [[stats]]},
    )
    compressed, _length, sha256 = encode_report(verify_workflow_output)
    decoded = decode_report(compressed, sha256)
    assert decoded.workflow_results is not None
    recovered = decoded.workflow_results.comparison_statistics[dataset_key][0][0].score
    assert recovered == [1.0]


# ---------------------------------------------------------------------------
# VerificationReportStore (real MongoDB)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_save_then_get_returns_the_same_report(
    verification_report_store_mongo: VerificationReportStore,
    verify_workflow_output: VerifyWorkflowOutput,
) -> None:
    """Test that save then get returns the same report."""
    # save() returns True on success, not the report
    assert await verification_report_store_mongo.save(verify_workflow_output) is True
    loaded = await verification_report_store_mongo.get(
        verify_workflow_output.workflow_id
    )
    assert loaded == verify_workflow_output


@pytest.mark.asyncio
async def test_get_missing_workflow_returns_none(
    verification_report_store_mongo: VerificationReportStore,
) -> None:
    """Test that get on a missing workflow returns None."""
    # A miss is None, not an exception; only a damaged payload raises
    assert await verification_report_store_mongo.get("missing-workflow-id") is None


@pytest.mark.asyncio
async def test_stored_workflow_ids_returns_only_the_stored_ones(
    verification_report_store_mongo: VerificationReportStore,
    verify_workflow_output: VerifyWorkflowOutput,
    mongo_test_client: AsyncIOMotorClient,
) -> None:
    """The listing's lookup: which of the given IDs have a stored report."""
    stored_id = verify_workflow_output.workflow_id
    await verification_report_store_mongo.save(verify_workflow_output)
    assert await verification_report_store_mongo.stored_workflow_ids([stored_id, "never-stored"]) == {stored_id}
    assert await verification_report_store_mongo.stored_workflow_ids([]) == set()
    # It never decodes, so a damaged report still counts as stored: GET answers
    # it with the corrupt 503, not the "no longer retained" 404
    await _reports_collection(mongo_test_client).update_one(
        {"workflow_id": stored_id}, {"$set": {"encoding": "xml-v9"}},
    )
    assert await verification_report_store_mongo.stored_workflow_ids([stored_id]) == {stored_id}


def _reports_collection(
    mongo_test_client: AsyncIOMotorClient,
) -> AsyncIOMotorCollection:
    # The store's own collection, so a test can tamper with a stored document
    settings = get_settings()
    database = mongo_test_client.get_database(settings.mongodb_database)
    return database.get_collection(settings.mongodb_collection_verify_reports)


@pytest.mark.asyncio
async def test_save_rejects_an_unfinished_report(
    verification_report_store_mongo: VerificationReportStore,
    verify_workflow_output: VerifyWorkflowOutput,
) -> None:
    """An in-progress report is a caller mistake, and nothing is written."""
    verify_workflow_output.workflow_status = VerifyWorkflowStatus.IN_PROGRESS
    with pytest.raises(ValueError) as excinfo:
        await verification_report_store_mongo.save(verify_workflow_output)
    # A caller mistake, not stored damage: ValueError, never ReportCorrupt
    assert not isinstance(excinfo.value, ReportCorrupt)
    assert (
        await verification_report_store_mongo.get(verify_workflow_output.workflow_id)
        is None
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "encoding",
    # A newer format this code does not know, a missing tag, and a value that is
    # not a string at all (unhashable, so a bare dict lookup would raise TypeError)
    ["xml-v9", None, ["json-gzip-v1"]],
    ids=["unknown", "missing", "not-a-string"],
)
async def test_get_rejects_an_unknown_encoding(
    verification_report_store_mongo: VerificationReportStore,
    verify_workflow_output: VerifyWorkflowOutput,
    mongo_test_client: AsyncIOMotorClient,
    encoding: Any,
) -> None:
    """A stored document whose tag has no decoder is not decoded."""
    await verification_report_store_mongo.save(verify_workflow_output)
    # Rewrite the tag behind the store's back
    await _reports_collection(mongo_test_client).update_one(
        {"workflow_id": verify_workflow_output.workflow_id},
        {"$set": {"encoding": encoding}},
    )
    with pytest.raises(ReportCorrupt, match="Unsupported encoding"):
        await verification_report_store_mongo.get(verify_workflow_output.workflow_id)


@pytest.mark.asyncio
async def test_a_json_gzip_v1_report_stays_readable(
    verification_report_store_mongo: VerificationReportStore,
    verify_workflow_output: VerifyWorkflowOutput,
    mongo_test_client: AsyncIOMotorClient,
) -> None:
    """A report stored as json-gzip-v1 reads back whatever REPORT_ENCODING says.

    Stored reports are never rewritten, so a tag that was ever written keeps
    needing its decoder. The document is built here by hand, not with
    encode_report or save, so this keeps testing the v1 format after
    REPORT_ENCODING moves on, and fails if the v1 decoder is dropped.
    """
    raw = json.dumps(verify_workflow_output.model_dump(mode="json")).encode("utf-8")
    # Only the fields get() reads
    await _reports_collection(mongo_test_client).insert_one({
        "workflow_id": verify_workflow_output.workflow_id,
        "workflow_run_id": verify_workflow_output.workflow_run_id,
        "owner_sub": verify_workflow_output.owner_sub,
        "workflow_status": verify_workflow_output.workflow_status.value,
        "encoding": "json-gzip-v1",
        "sha256": hashlib.sha256(raw).hexdigest(),
        "payload": gzip.compress(raw),
    })
    loaded = await verification_report_store_mongo.get(verify_workflow_output.workflow_id)
    assert loaded == verify_workflow_output


@pytest.mark.asyncio
async def test_get_rejects_a_replaced_payload(
    verification_report_store_mongo: VerificationReportStore,
    verify_workflow_output: VerifyWorkflowOutput,
    mongo_test_client: AsyncIOMotorClient,
) -> None:
    """Replacing the stored bytes fails the integrity check."""
    await verification_report_store_mongo.save(verify_workflow_output)
    # The digest still matches the original, so only the hash check can catch this
    other = verify_workflow_output.model_copy(deep=True)
    other.compare_settings.user_description = "a different finished report"
    other_payload, _length, _sha256 = encode_report(other)
    await _reports_collection(mongo_test_client).update_one(
        {"workflow_id": verify_workflow_output.workflow_id},
        {"$set": {"payload": other_payload}},
    )
    with pytest.raises(ReportCorrupt, match="SHA-256 mismatch"):
        await verification_report_store_mongo.get(verify_workflow_output.workflow_id)


# ---------------------------------------------------------------------------
# The decoded report must belong to the row it was read from
# ---------------------------------------------------------------------------


async def _tamper(
    mongo_test_client: AsyncIOMotorClient, row_id: str, **fields: Any,
) -> None:
    """Rewrite index fields behind the store's back, leaving the bytes and digest intact."""
    await _reports_collection(mongo_test_client).update_one(
        {"workflow_id": row_id}, {"$set": fields},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field, value, expected",
    [
        # workflow_id is covered by the dedicated test below: renaming the row's key
        # makes get() miss, so the mismatch has to be built the other way round.
        ("owner_sub", "auth0|intruder", "indexed as owned by auth0|intruder"),
        ("workflow_run_id", "a-different-run", "indexed as run a-different-run"),
        ("workflow_status", "FAILED", "indexed as FAILED"),
    ],
)
async def test_get_rejects_a_document_whose_index_disagrees_with_its_bytes(
    verification_report_store_mongo: VerificationReportStore,
    verify_workflow_output: VerifyWorkflowOutput,
    mongo_test_client: AsyncIOMotorClient,
    field: str,
    value: str,
    expected: str,
) -> None:
    """A valid digest over bytes that do not match the row's index fields is corruption.

    The digest proves the bytes are intact, not that they belong to this row. GET
    authorizes on the index ``owner_sub`` and copies the index ``workflow_status``
    into the ledger, so serving a mismatched document would act on one
    verification using another one's identity.
    """
    stored = verify_workflow_output.model_copy(deep=True)
    stored.workflow_run_id = "run-1"
    await verification_report_store_mongo.save(stored)
    await _tamper(mongo_test_client, stored.workflow_id, **{field: value})

    with pytest.raises(ReportCorrupt, match=expected):
        await verification_report_store_mongo.get(stored.workflow_id)


@pytest.mark.asyncio
async def test_get_rejects_a_row_holding_another_workflows_report(
    verification_report_store_mongo: VerificationReportStore,
    verify_workflow_output: VerifyWorkflowOutput,
    mongo_test_client: AsyncIOMotorClient,
) -> None:
    """A row whose bytes decode to a different workflow is corrupt, not a hit.

    This is the case the requested-id check catches: the document is indexed under
    the id the caller asked for, but the payload it holds belongs elsewhere.
    """
    stored = verify_workflow_output.model_copy(deep=True)
    stored.workflow_run_id = "run-1"
    await verification_report_store_mongo.save(stored)
    # Move the document to another key while leaving its payload alone.
    await _reports_collection(mongo_test_client).update_one(
        {"workflow_id": stored.workflow_id}, {"$set": {"workflow_id": "someone-elses-workflow"}},
    )

    with pytest.raises(ReportCorrupt, match="belongs to workflow"):
        await verification_report_store_mongo.get("someone-elses-workflow")


@pytest.mark.asyncio
async def test_get_rejects_a_payload_without_a_run_id_under_a_row_with_one(
    verification_report_store_mongo: VerificationReportStore,
    verify_workflow_output: VerifyWorkflowOutput,
    mongo_test_client: AsyncIOMotorClient,
) -> None:
    """A missing run id on one side is a mismatch, not a reason to skip the comparison.

    ``save`` copies the run id from the payload into the row, so the two can only
    disagree if the document was damaged after it was written.
    """
    stored = verify_workflow_output.model_copy(deep=True)
    stored.workflow_run_id = None
    await verification_report_store_mongo.save(stored)
    await _tamper(mongo_test_client, stored.workflow_id, workflow_run_id="run-9")

    with pytest.raises(ReportCorrupt, match="indexed as run run-9"):
        await verification_report_store_mongo.get(stored.workflow_id)


@pytest.mark.asyncio
async def test_get_rejects_a_stored_report_that_is_not_terminal(
    verification_report_store_mongo: VerificationReportStore,
    verify_workflow_output: VerifyWorkflowOutput,
    mongo_test_client: AsyncIOMotorClient,
) -> None:
    """``save`` never writes an unfinished report, so finding one is damage.

    The row and the payload agree here (both say IN_PROGRESS, digest intact), so
    only the terminal check can catch it. Served, it would answer IN_PROGRESS
    before Temporal is ever asked, and the caller would poll forever.
    """
    stored = verify_workflow_output.model_copy(deep=True)
    stored.workflow_run_id = "run-1"
    await verification_report_store_mongo.save(stored)
    unfinished = stored.model_copy(deep=True)
    unfinished.workflow_status = VerifyWorkflowStatus.IN_PROGRESS
    payload, length, sha256 = encode_report(unfinished)
    await _tamper(mongo_test_client, stored.workflow_id, payload=payload, sha256=sha256,
                  uncompressed_bytes=length, workflow_status="IN_PROGRESS")

    with pytest.raises(ReportCorrupt, match="non-terminal status IN_PROGRESS"):
        await verification_report_store_mongo.get(stored.workflow_id)


@pytest.mark.asyncio
async def test_a_consistent_report_still_round_trips(
    verification_report_store_mongo: VerificationReportStore,
    verify_workflow_output: VerifyWorkflowOutput,
) -> None:
    """The identity check must not reject a correctly associated report."""
    stored = verify_workflow_output.model_copy(deep=True)
    stored.workflow_run_id = "run-1"
    stored.owner_sub = "auth0|owner"
    await verification_report_store_mongo.save(stored)

    assert await verification_report_store_mongo.get(stored.workflow_id) == stored


@pytest.mark.asyncio
async def test_second_save_keeps_the_original_report(
    verification_report_store_mongo: VerificationReportStore,
    verify_workflow_output: VerifyWorkflowOutput,
) -> None:
    """A later save of the same workflow_id does not replace the stored report."""
    original = verify_workflow_output.model_copy(deep=True)
    changed = verify_workflow_output.model_copy(deep=True)
    changed.compare_settings.user_description = "changed after the first save"
    assert await verification_report_store_mongo.save(original) is True
    # False, not an exception: losing the write is an expected outcome
    assert await verification_report_store_mongo.save(changed) is False
    assert await verification_report_store_mongo.get(original.workflow_id) == original


@pytest.mark.asyncio
async def test_concurrent_saves_one_wins(
    verification_report_store_mongo: VerificationReportStore,
    verify_workflow_output: VerifyWorkflowOutput,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two concurrent saves of the same workflow leave exactly one stored report."""
    store = verification_report_store_mongo
    real_find_one = store._collection.find_one
    arrived = 0
    release = asyncio.Event()

    async def wait_until_both_have_arrived(*args: Any, **kwargs: Any) -> Any:
        nonlocal arrived
        found = await real_find_one(*args, **kwargs)
        arrived += 1
        if arrived == 2:
            release.set()
        await asyncio.wait_for(release.wait(), timeout=5)
        return found

    monkeypatch.setattr(store._collection, "find_one", wait_until_both_have_arrived)
    results = await asyncio.gather(
        store.save(verify_workflow_output),
        store.save(verify_workflow_output),
    )
    assert sorted(results) == [False, True]


@pytest.mark.asyncio
async def test_small_report_is_stored_inline(
    verification_report_store_mongo: VerificationReportStore,
    verify_workflow_output: VerifyWorkflowOutput,
    mongo_test_client: AsyncIOMotorClient,
) -> None:
    """A small report is stored inline in the document."""
    assert await verification_report_store_mongo.save(verify_workflow_output) is True
    document = await _reports_collection(mongo_test_client).find_one(
        {"workflow_id": verify_workflow_output.workflow_id}
    )
    assert document is not None
    # Under the threshold: bytes in the document, no GridFS file at all
    assert document.get("payload") is not None
    assert document.get("file_id") is None
    assert (
        await verification_report_store_mongo.get(verify_workflow_output.workflow_id) == verify_workflow_output
    )


@pytest.mark.asyncio
async def test_large_report_is_stored_in_gridfs(
    verification_report_store_mongo: VerificationReportStore,
    verify_workflow_output: VerifyWorkflowOutput,
    mongo_test_client: AsyncIOMotorClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A large report is stored in GridFS."""
    # A zero threshold forces every report down the GridFS path
    monkeypatch.setattr(
        "biosim_server.biosim_verify.report_store.INLINE_PAYLOAD_MAX_BYTES",
        0,
    )
    assert await verification_report_store_mongo.save(verify_workflow_output) is True
    document = await _reports_collection(mongo_test_client).find_one(
        {"workflow_id": verify_workflow_output.workflow_id}
    )
    assert document is not None
    # Over the threshold: no inline bytes, a file_id instead
    assert document.get("payload") is None
    assert document.get("file_id") is not None
    # The reader does not care which path was taken
    assert (
        await verification_report_store_mongo.get(verify_workflow_output.workflow_id) == verify_workflow_output
    )


@pytest.mark.asyncio
async def test_get_rejects_a_document_with_no_bytes(
    verification_report_store_mongo: VerificationReportStore,
    verify_workflow_output: VerifyWorkflowOutput,
    mongo_test_client: AsyncIOMotorClient,
) -> None:
    """A document with no payload or file_id is rejected."""
    await verification_report_store_mongo.save(verify_workflow_output)
    # Strip the bytes but leave the row, so the document is damaged, not absent
    await _reports_collection(mongo_test_client).update_one(
        {"workflow_id": verify_workflow_output.workflow_id},
        {"$unset": {"payload": ""}},
    )
    with pytest.raises(ReportCorrupt, match="No payload or file_id in document"):
        await verification_report_store_mongo.get(verify_workflow_output.workflow_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("damaged", ["not bytes", {"a": 1}, 5], ids=["str", "dict", "int"])
async def test_get_rejects_an_inline_payload_that_is_not_bytes(
    verification_report_store_mongo: VerificationReportStore,
    verify_workflow_output: VerifyWorkflowOutput,
    mongo_test_client: AsyncIOMotorClient,
    damaged: object,
) -> None:
    """A payload of the wrong BSON type is corruption, not a store outage.

    Before the type check, bytes() raised TypeError on a string or dict, which
    GET classifies as an unreachable store (503 with Retry-After, forever after
    retention) instead of the corrupt 503 the repair procedure starts from.
    """
    await verification_report_store_mongo.save(verify_workflow_output)
    await _reports_collection(mongo_test_client).update_one(
        {"workflow_id": verify_workflow_output.workflow_id},
        {"$set": {"payload": damaged}},
    )
    with pytest.raises(ReportCorrupt, match="not bytes"):
        await verification_report_store_mongo.get(verify_workflow_output.workflow_id)


@pytest.mark.asyncio
async def test_losing_gridfs_save_deletes_its_upload(
    verification_report_store_mongo: VerificationReportStore,
    verify_workflow_output: VerifyWorkflowOutput,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A save that loses the write-once race deletes the GridFS upload."""
    store = verification_report_store_mongo
    assert await store.save(verify_workflow_output) is True

    async def pretend_missing(*args: Any, **kwargs: Any) -> Any:
        # Hide the committed row so the next save takes the slow path
        return None

    with monkeypatch.context() as patched:
        patched.setattr(store._collection, "find_one", pretend_missing)
        patched.setattr(
            "biosim_server.biosim_verify.report_store.INLINE_PAYLOAD_MAX_BYTES",
            0,
        )
        # The insert hits the unique index, so this save loses
        assert await store.save(verify_workflow_output) is False

    # The loser's upload was cleaned up rather than left orphaned
    count = 0
    async for _stored in store._files.find({}):
        count += 1
    assert count == 0
    # And the winner's report is still readable
    assert await store.get(verify_workflow_output.workflow_id) == verify_workflow_output


@pytest_asyncio.fixture
async def stray_unique_index(
    verification_report_store_mongo: VerificationReportStore,
    mongo_test_client: AsyncIOMotorClient,
) -> AsyncGenerator[str, None]:
    """A unique index on a field the store never writes; yields its name.

    Every report is missing ``report_id``, and a unique index treats a missing
    value as null, so the first report takes the only null slot and the index
    rejects every later one.
    """
    reports = _reports_collection(mongo_test_client)
    name = await reports.create_index("report_id", unique=True)
    yield name
    # The Mongo container outlives this test, so a leftover index would reject
    # other tests' saves. The test may already have dropped it.
    if name in await reports.index_information():
        await reports.drop_index(name)


@pytest.mark.asyncio
async def test_save_raises_when_another_unique_index_rejects_it(
    verification_report_store_mongo: VerificationReportStore,
    verify_workflow_output: VerifyWorkflowOutput,
    mongo_test_client: AsyncIOMotorClient,
    stray_unique_index: str,
) -> None:
    """A report that was not stored is an error, not "already stored"."""
    store = verification_report_store_mongo
    second = verify_workflow_output.model_copy(update={"workflow_id": "second_workflow_id"})
    assert await store.save(verify_workflow_output) is True

    with pytest.raises(DuplicateKeyError, match=stray_unique_index):
        await store.save(second)
    assert await store.get(second.workflow_id) is None

    # Dropping the index is the whole repair: the activity's next retry stores it
    await _reports_collection(mongo_test_client).drop_index(stray_unique_index)
    assert await store.save(second) is True
    assert await store.get(second.workflow_id) == second


@pytest.mark.asyncio
@pytest.mark.usefixtures("stray_unique_index")
async def test_gridfs_save_rejected_by_another_unique_index_deletes_its_upload(
    verification_report_store_mongo: VerificationReportStore,
    verify_workflow_output: VerifyWorkflowOutput,
    mongo_test_client: AsyncIOMotorClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The save raises, but still cleans up; each retry would leak a file otherwise."""
    store = verification_report_store_mongo
    monkeypatch.setattr(
        "biosim_server.biosim_verify.report_store.INLINE_PAYLOAD_MAX_BYTES",
        0,
    )
    second = verify_workflow_output.model_copy(update={"workflow_id": "second_workflow_id"})
    assert await store.save(verify_workflow_output) is True

    with pytest.raises(DuplicateKeyError):
        await store.save(second)

    # Uploads are named after their workflow: only the first report's remains
    files = mongo_test_client[get_settings().mongodb_database][f"{GRIDFS_BUCKET}.files"]
    assert [file["filename"] async for file in files.find({})] == [
        verify_workflow_output.workflow_id
    ]
    assert await store.get(verify_workflow_output.workflow_id) == verify_workflow_output


@pytest.mark.asyncio
async def test_get_rejects_a_gridfs_file_with_no_chunks(
    verification_report_store_mongo: VerificationReportStore,
    verify_workflow_output: VerifyWorkflowOutput,
    mongo_test_client: AsyncIOMotorClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A file whose chunks are gone is damaged, not missing."""
    # Force the GridFS path so there is a file whose chunks can be removed
    monkeypatch.setattr(
        "biosim_server.biosim_verify.report_store.INLINE_PAYLOAD_MAX_BYTES",
        0,
    )
    assert await verification_report_store_mongo.save(verify_workflow_output) is True
    settings = get_settings()
    chunks = mongo_test_client.get_database(settings.mongodb_database).get_collection(
        f"{GRIDFS_BUCKET}.chunks"
    )
    # The file row survives; only its bytes are gone
    await chunks.delete_many({})
    with pytest.raises(ReportCorrupt, match="Stored file is missing"):
        await verification_report_store_mongo.get(verify_workflow_output.workflow_id)

@pytest.mark.asyncio
async def test_get_rejects_a_missing_gridfs_file(
    verification_report_store_mongo: VerificationReportStore,
    verify_workflow_output: VerifyWorkflowOutput,
    mongo_test_client: AsyncIOMotorClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A file whose row is gone is damaged, not missing."""
    # Force the GridFS path so the document points at a file
    monkeypatch.setattr(
        "biosim_server.biosim_verify.report_store.INLINE_PAYLOAD_MAX_BYTES",
        0,
    )
    assert await verification_report_store_mongo.save(verify_workflow_output) is True

    document = await _reports_collection(mongo_test_client).find_one(
        {"workflow_id": verify_workflow_output.workflow_id}
    )

    assert document is not None
    # Remove the file row itself, unlike the chunks test above. Await the
    # future: delete starts on a background thread, and get() can otherwise
    # read the file before that thread finishes.
    await verification_report_store_mongo._files.delete(document["file_id"])

    with pytest.raises(ReportCorrupt, match="Stored file is missing"):
        await verification_report_store_mongo.get(verify_workflow_output.workflow_id)

@pytest.mark.asyncio
async def test_get_rejects_a_document_with_no_sha256(
    verification_report_store_mongo: VerificationReportStore,
    verify_workflow_output: VerifyWorkflowOutput,
    mongo_test_client: AsyncIOMotorClient,
) -> None:
    """A document with no sha256 is rejected before decoding."""
    assert await verification_report_store_mongo.save(verify_workflow_output) is True
    # Drop the digest but keep the bytes: without it the payload cannot be
    # integrity-checked, so the read must refuse rather than decode blindly
    await _reports_collection(mongo_test_client).update_one(
        {"workflow_id": verify_workflow_output.workflow_id},
        {"$unset": {"sha256": ""}},
    )
    with pytest.raises(ReportCorrupt, match="no sha256"):
        await verification_report_store_mongo.get(verify_workflow_output.workflow_id)