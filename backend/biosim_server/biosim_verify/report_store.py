"""Durable storage for finished verification reports.

A verification's result lives in three places over its life, and this module
owns the third: the Temporal workflow result (gone once retention passes), the
``BiosimCompare`` ledger row (identity and status, not the report itself), and
the report bytes kept here.

Two halves: ``encode_report`` / ``decode_report`` are the pure codec, and
``VerificationReportStore`` keeps one document per verification in
``BiosimVerifyReports`` holding the index fields plus the report bytes, either
inline or by GridFS reference.

A report is stored one of two ways, decided by its compressed size. Below
``INLINE_PAYLOAD_MAX_BYTES`` the bytes sit in the document itself; above it they
go to GridFS and the document keeps only a ``file_id``. The reason is BSON's
16 MB document ceiling: a large comparison would fail the insert outright, so
the threshold stays well under it. Readers do not need to know which path was
taken -- ``get`` accepts either. At Temporal's default 2 MB payload limit the
GridFS path never runs: a report too large to store inline is too large to reach
the store at all (``backend/CLAUDE.md``, BiosimVerifyReports, has the numbers).

Two properties are load-bearing. **Determinism**: the same report always
encodes to the same bytes and digest, so two writers recovering the same
execution converge on one stored object. **Integrity**: every read re-checks
the SHA-256, so a damaged payload raises ``ReportCorrupt`` instead of being
served as a plausible report.

``save`` is write-once and reports it: a second save for the same
``workflow_id`` returns ``False`` rather than replacing the stored report. A
save that any other unique index rejects raises, because nothing was stored.
"""

import asyncio
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, UTC
import gzip
import hashlib
import json
from typing import Any

from gridfs.errors import GridFSError
from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorGridFSBucket
from pymongo.errors import DuplicateKeyError

from biosim_server.biosim_verify.models import VerifyWorkflowOutput
from biosim_server.config import get_settings


class ReportCorrupt(ValueError):
    """A stored report could not be read back."""


# The tag written beside every new report. Stored reports are never rewritten,
# so each keeps the tag it was saved with, and every tag ever written must stay
# a key of _DECODERS. To change the encoding, add a decoder under a new tag and
# point this at it; keep the old decoder. Dropping it would turn every report
# saved under that tag into a ReportCorrupt, a 503 that no retry repairs.
REPORT_ENCODING = "json-gzip-v1"

# BSON documents are limited to 16 MB. Anything larger is stored in GridFS.
# 1 MB is deliberately far below that ceiling: it leaves room for the index
# fields and keeps the common case (a small report) in a single document read.
INLINE_PAYLOAD_MAX_BYTES = 1_000_000

# GridFS stores a file as one document in this collection's ".files" and its
# bytes in ".chunks". The test fixtures import this name to clear both.
GRIDFS_BUCKET = "biosim-verify-reports"


def encode_report(output: VerifyWorkflowOutput) -> tuple[bytes, int, str]:
    # mode="json" renders datetimes and enums as JSON scalars; allow_nan keeps
    # NaN/Infinity, which real comparison scores contain; ensure_ascii=False
    # writes UTF-8 instead of \uXXXX escapes.
    json_data = json.dumps(
        output.model_dump(mode="json"),
        allow_nan=True,
        ensure_ascii=False,
    )
    raw = json_data.encode("utf-8")
    # mtime=0 keeps the gzip header identical across runs, so the same report
    # always produces the same bytes.
    compressed = gzip.compress(raw, mtime=0)
    # The digest covers the uncompressed JSON, not the gzip output.
    return compressed, len(raw), hashlib.sha256(raw).hexdigest()


def decode_report(compressed: bytes, expected_sha256: str) -> VerifyWorkflowOutput:
    # Every failure below becomes ReportCorrupt, so callers have one exception to
    # handle and can treat any of them as "this report is unusable".
    try:
        decompressed = gzip.decompress(compressed)
    except Exception as e:
        raise ReportCorrupt(f"Decompression failed: {e}") from e
    try:
        json_data = decompressed.decode("utf-8")
    except Exception as e:
        raise ReportCorrupt(f"JSON decoding failed: {e}") from e
    if hashlib.sha256(decompressed).hexdigest() != expected_sha256:
        raise ReportCorrupt("SHA-256 mismatch")
    try:
        output = VerifyWorkflowOutput.model_validate_json(json_data)
    except Exception as e:
        raise ReportCorrupt(f"JSON validation failed: {e}") from e
    return output


# Every encoding tag a stored report may carry, mapped to its decoder. Keyed by
# the literal, not by REPORT_ENCODING, so moving REPORT_ENCODING on cannot drop
# the old entry by accident. Remove an entry only once no stored report
# carries that tag.
_DECODERS: Mapping[str, Callable[[bytes, str], VerifyWorkflowOutput]] = {
    "json-gzip-v1": decode_report,
}


def _check_document_identity(
    document: Mapping[str, Any], output: VerifyWorkflowOutput, requested_workflow_id: str,
) -> None:
    """Refuse a document whose index fields disagree with the payload it holds.

    The digest proves the bytes are intact; it says nothing about whether they
    belong to this row. A document can be assembled from one report's bytes and
    another report's index fields -- a partial restore, a bad migration, a manual
    edit -- and every field GET acts on comes from the index side: ``owner_sub``
    decides authorization, ``workflow_status`` is copied into the ledger, and
    ``workflow_id`` is what the caller asked for. Serving that mix would authorize
    and record one verification using another one's identity.

    ``workflow_run_id`` is compared exactly, including when it is unset. ``save``
    copies every index field from the payload, so a document this store wrote
    has the same run id on both sides, unset or not; a payload without one under
    a row that has one is a mismatch like any other.

    The report must also be terminal. ``save`` refuses anything else, so a
    stored ``IN_PROGRESS`` report is damage. Serving it would be worse than a
    503: the store answers before Temporal does, so the caller would poll a
    status that can never change, and nothing would flag the copy for repair.
    """
    if output.workflow_id != requested_workflow_id:
        raise ReportCorrupt(
            f"Stored report belongs to workflow {output.workflow_id}, not {requested_workflow_id}"
        )
    if document.get("workflow_id") != output.workflow_id:
        raise ReportCorrupt(
            f"Stored document is indexed as {document.get('workflow_id')} "
            f"but holds the report for {output.workflow_id}"
        )
    if document.get("owner_sub") != output.owner_sub:
        raise ReportCorrupt(
            f"Stored document is indexed as owned by {document.get('owner_sub')} "
            f"but holds a report owned by {output.owner_sub}"
        )
    if document.get("workflow_run_id") != output.workflow_run_id:
        raise ReportCorrupt(
            f"Stored document is indexed as run {document.get('workflow_run_id')} "
            f"but holds the report for run {output.workflow_run_id}"
        )
    if document.get("workflow_status") != output.workflow_status.value:
        raise ReportCorrupt(
            f"Stored document is indexed as {document.get('workflow_status')} "
            f"but holds a {output.workflow_status.value} report"
        )
    if not output.workflow_status.is_done:
        raise ReportCorrupt(
            f"Stored report has the non-terminal status {output.workflow_status.value}"
        )


class VerificationReportStore:
    """Write-once store of finished verification reports (BiosimVerifyReports)."""

    def __init__(self, db_client: AsyncIOMotorClient) -> None:
        settings = get_settings()
        database = db_client.get_database(settings.mongodb_database)
        self._collection = database.get_collection(
            settings.mongodb_collection_verify_reports
        )
        self._files = AsyncIOMotorGridFSBucket(database, bucket_name=GRIDFS_BUCKET)

    async def ensure_indexes(self) -> None:
        # The unique index is what makes save() write-once; it must exist before
        # the first save, or two writers can both insert.
        await self._collection.create_index("workflow_id", unique=True)

    async def save(self, output: VerifyWorkflowOutput) -> bool:
        # A caller mistake, not stored damage: nothing is encoded or written.
        if not output.workflow_status.is_done:
            raise ValueError("Only a finished verification can be stored")
        # Cheap path once a save has committed. Two in-flight saves can both
        # pass this check; the unique index below is what decides the winner.
        if (
            await self._collection.find_one({"workflow_id": output.workflow_id})
            is not None
        ):
            return False
        # Compression is CPU-bound, so keep it off the event loop.
        compressed, length, sha256 = await asyncio.to_thread(encode_report, output)
        # The index fields are duplicated out of the payload so a listing can be
        # served without decompressing every report.
        document: dict[str, Any] = {
            "workflow_id": output.workflow_id,
            "workflow_run_id": output.workflow_run_id,
            "owner_sub": output.owner_sub,
            "workflow_status": output.workflow_status.value,
            "saved_at": datetime.now(UTC),
            "encoding": REPORT_ENCODING,
            "uncompressed_bytes": length,
            "sha256": sha256,
        }
        file_id = None
        # Small reports stay in the document; large ones go to GridFS.
        if len(compressed) <= INLINE_PAYLOAD_MAX_BYTES:
            document["payload"] = compressed
        else:
            # Upload before the insert, so the document only ever points at a
            # file that already exists. The reverse order would let a reader find
            # a file_id with no file behind it.
            # Anything that stops the insert leaves the upload unreferenced: a
            # crash between the two writes, a non-duplicate insert error, or the
            # activity being cancelled. Only the duplicate case below cleans up;
            # the rest leak one blob that nothing points at and nothing reads.
            file_id = await self._files.upload_from_stream(
                output.workflow_id,
                compressed,
                metadata={"sha256": sha256, "encoding": REPORT_ENCODING},
            )
            document["file_id"] = file_id
        try:
            await self._collection.insert_one(document)
        except DuplicateKeyError as e:
            # The upload is now unreferenced, so remove it rather than leak it.
            if file_id is not None:
                await self._files.delete(file_id)
            # Only a conflict on workflow_id means this report is already stored.
            # Any other unique index on the collection is a stray one, and False
            # would report a lost report as saved.
            if (e.details or {}).get("keyPattern") != {"workflow_id": 1}:
                raise
            # Lost the race against a concurrent save: the first report stands.
            return False
        return True

    async def stored_workflow_ids(self, workflow_ids: Sequence[str]) -> set[str]:
        """The subset of *workflow_ids* that have a stored report.

        One indexed read that projects only ``workflow_id``: no payload is
        fetched or decoded, so a damaged report still counts as stored, and the
        cost is bounded by the listing page size, not by report size.
        """
        if not workflow_ids:
            return set()
        cursor = self._collection.find(
            {"workflow_id": {"$in": list(workflow_ids)}},
            projection={"workflow_id": 1, "_id": 0},
        )
        return {doc["workflow_id"] for doc in await cursor.to_list(length=len(workflow_ids))}

    async def get(self, workflow_id: str) -> VerifyWorkflowOutput | None:
        document = await self._collection.find_one({"workflow_id": workflow_id})
        # No row means never stored (or removed): a miss, not an error.
        if document is None:
            return None
        # An unknown or missing tag means a format this code cannot read; refuse
        # it rather than misread it. A damaged document can hold any BSON value
        # here, and a list or dict would make the lookup raise TypeError.
        encoding = document.get("encoding")
        decoder = _DECODERS.get(encoding) if isinstance(encoding, str) else None
        if decoder is None:
            raise ReportCorrupt(f"Unsupported encoding: {encoding}")
        # Either the bytes are inline or they are in GridFS; a document with
        # neither is damaged, not a miss.
        inline = document.get("payload")
        if inline is not None:
            # BSON binary comes back as bytes. Any other value is damage, and
            # bytes() on it would raise TypeError (a string, a sub-document) or
            # quietly build zero bytes (an int); a TypeError would reach GET as
            # an unreachable store and be answered with a retry hint forever.
            if not isinstance(inline, bytes):
                raise ReportCorrupt(f"Inline payload is a {type(inline).__name__}, not bytes")
            payload = inline
        elif document.get("file_id") is not None:
            try:
                grid_out = await self._files.open_download_stream(document["file_id"])
                payload = await grid_out.read()
            # The file row or its chunks are gone: the report is unreadable.
            except GridFSError as e:
                raise ReportCorrupt(f"Stored file is missing: {e}") from e
        else:
            raise ReportCorrupt("No payload or file_id in document")
        sha256 = document.get("sha256")
        # A document without a digest cannot be integrity-checked, so it is
        # damaged rather than decodable. Narrowing here also tells mypy the
        # value is a str before it reaches decode_report.
        if not isinstance(sha256, str):
            raise ReportCorrupt("Report document has no sha256")
        # Decompression is CPU-bound, so keep it off the event loop.
        output = await asyncio.to_thread(decoder, payload, sha256)
        # The digest proves the bytes are intact, not that they belong to this row.
        # A document whose index fields disagree with the payload it points at is
        # damaged in a way the digest cannot see, and GET would then authorize and
        # record a ledger status from the wrong report's identity.
        _check_document_identity(document, output, workflow_id)
        return output