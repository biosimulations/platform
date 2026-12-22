import hashlib
import logging
import uuid
from pathlib import Path
from typing import Literal

import aiofiles
from aiofiles import open as aiofiles_open
from fastapi import HTTPException, UploadFile

from biosim_server.common.storage import FileService
from biosim_server.config import get_settings
from biosim_server.biosim_omex import OmexDatabaseService
from biosim_server.biosim_omex.models import OmexFile

logger = logging.getLogger(__name__)

# OMEX archives are parsed in memory (zipfile), so every caller-reachable HTTP
# ingestion path is capped: multipart uploads are bounded while received
# (common/upload_limit.py, this cap plus framing) and their content re-checked
# exactly by read_upload_capped; `archive_url` downloads are streamed against
# the same cap. Internal local/raw helpers below are not HTTP ingestion and are
# not capped. 100 MiB (104,857,600 bytes) is far above any real archive and well
# inside a pod's memory budget; a hostile caller must not be able to OOM the
# process.
MAX_OMEX_MB = 100  # MiB (1024 * 1024 bytes), despite the historical name
MAX_OMEX_BYTES = MAX_OMEX_MB * 1024 * 1024
_UPLOAD_CHUNK_BYTES = 1024 * 1024


async def read_upload_capped(uploaded_file: UploadFile, *, max_bytes: int | None = None) -> bytes:
    """Read an OMEX upload, aborting as soon as it passes ``max_bytes``.

    Reads in chunks rather than ``await uploaded_file.read()`` so an oversized
    body is rejected mid-stream instead of after the whole thing is resident.
    ``max_bytes`` defaults to the module-level cap (resolved at call time, so
    tests and deployments can move the single knob).
    """
    limit = MAX_OMEX_BYTES if max_bytes is None else max_bytes
    limit_mb = max(limit // (1024 * 1024), 1)
    declared = uploaded_file.size
    if declared is not None and declared > limit:
        raise HTTPException(
            status_code=413,
            detail=f"Uploaded OMEX archive exceeds the {limit_mb} MiB limit",
        )
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await uploaded_file.read(_UPLOAD_CHUNK_BYTES)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise HTTPException(
                status_code=413,
                detail=f"Uploaded OMEX archive exceeds the {limit_mb} MiB limit",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _visibility_for_owner(owner: str | None) -> Literal["public", "private"]:
    return "private" if owner is not None else "public"


async def hash_file_md5(file_path: Path) -> str:
    hash_func = hashlib.md5()
    async with aiofiles.open(file_path, 'rb') as file:
        while chunk := await file.read(8192):
            hash_func.update(chunk)
    return hash_func.hexdigest()


async def hash_bytes_md5(file_contents: bytes) -> str:
    hash_func = hashlib.md5()
    hash_func.update(file_contents)
    return hash_func.hexdigest()


async def get_cached_omex_file_from_upload(
    file_service: FileService,
    omex_database: OmexDatabaseService,
    uploaded_file: UploadFile,
    *,
    owner: str | None = None,
) -> OmexFile:
    contents = await read_upload_capped(uploaded_file)
    return await get_cached_omex_file_from_raw(
        file_service, omex_database, contents, uploaded_file.filename, owner=owner
    )


async def get_cached_omex_file_from_local(
    file_service: FileService,
    omex_database: OmexDatabaseService,
    omex_file: Path,
    filename: str,
) -> OmexFile:
    async with aiofiles_open(omex_file, 'rb') as file:
        contents = await file.read()
    return await get_cached_omex_file_from_raw(file_service, omex_database, contents, filename)


async def _ensure_stored(
    file_service: FileService, gcs_path: str, omex_file_contents: bytes, file_hash_md5: str,
) -> None:
    """Store the archive again if an existing row points at bytes storage no longer has.

    A row only records where the bytes were put: a storage reset, a backend or
    bucket switch, or a deleted object leaves it pointing at nothing, and every
    simulator that is not served from cache then fails to download the archive.
    The caller holds the exact bytes (their MD5 is the row's key), so writing
    them back to the row's path repairs it; doing it twice is harmless.
    """
    if await file_service.exists(gcs_path):
        return
    logger.warning(
        f"Stored bytes for OMEX hash {file_hash_md5} are missing at {gcs_path}; storing them again"
    )
    await file_service.upload_bytes(file_contents=omex_file_contents, gcs_path=gcs_path)


async def get_cached_omex_file_from_raw(
    file_service: FileService,
    omex_database: OmexDatabaseService,
    omex_file_contents: bytes,
    filename: str | None,
    *,
    owner: str | None = None,
) -> OmexFile:

    file_hash_md5: str = hashlib.md5(omex_file_contents).hexdigest()
    logger.info(f"processing downloaded OMEX file with hash {file_hash_md5}")
    visibility = _visibility_for_owner(owner)

    omex_file: OmexFile | None = await omex_database.get_omex_file_by_hash_and_owner(
        file_hash_md5, owner
    )
    if omex_file is not None:
        logger.info(f"OMEX file with hash {file_hash_md5} already exists for this owner")
        await _ensure_stored(file_service, omex_file.omex_gcs_path, omex_file_contents, file_hash_md5)
        return omex_file

    sibling = await omex_database.get_omex_file(file_hash_md5=file_hash_md5)
    filename = Path(filename or (uuid.uuid4().hex + ".omex")).name
    if sibling is not None:
        logger.info(
            f"Reusing stored bytes for hash {file_hash_md5} with a new owner/visibility row"
        )
        await _ensure_stored(file_service, sibling.omex_gcs_path, omex_file_contents, file_hash_md5)
        omex_file = OmexFile(
            file_hash_md5=file_hash_md5,
            omex_gcs_path=sibling.omex_gcs_path,
            uploaded_filename=filename,
            bucket_name=sibling.bucket_name,
            file_size=sibling.file_size,
            owner=owner,
            visibility=visibility,
        )
        return await omex_database.insert_omex_file(omex_file=omex_file)

    logger.info(
        f"OMEX file with hash {file_hash_md5} does not exist in database, "
        "will upload to GCS and store in database"
    )
    gcs_path = str(Path("verify") / "omex" / f"{file_hash_md5}.omex")
    full_gcs_path: str = await file_service.upload_bytes(
        file_contents=omex_file_contents, gcs_path=gcs_path
    )
    logger.info(f"Uploaded file to GCS at {full_gcs_path}")
    omex_file = OmexFile(
        file_hash_md5=file_hash_md5,
        omex_gcs_path=full_gcs_path,
        uploaded_filename=filename,
        bucket_name=get_settings().storage_bucket,
        file_size=len(omex_file_contents),
        owner=owner,
        visibility=visibility,
    )
    return await omex_database.insert_omex_file(omex_file=omex_file)

