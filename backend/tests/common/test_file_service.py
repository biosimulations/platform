import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import ClientResponseError
from botocore.exceptions import ClientError

from biosim_server.common.storage import FileServiceGCS, FileServiceLocal
from biosim_server.common.storage.file_service_minio import FileServiceMinio
from biosim_server.common.storage.gcs_aio import gcs_object_exists
from biosim_server.config import get_settings


@pytest.mark.asyncio
async def test_file_service_local(file_service_local: FileServiceLocal, tmp_path: Path) -> None:
    expected_file_content = b"Hello, World!"
    file_service = file_service_local
    gcs_path = "some/gcs/path/fname.txt"
    orig_file_path = tmp_path / "source.txt"

    with open(orig_file_path, "wb") as f:
        f.write(expected_file_content)

    # upload the file
    returned_gcs_path = await file_service.upload_file(orig_file_path, gcs_path)
    assert returned_gcs_path == gcs_path

    # download the file
    new_file_path = tmp_path / "downloaded.txt"
    await file_service.download_file(gcs_path, new_file_path)
    assert new_file_path.exists()
    with open(new_file_path, "rb") as f:
        content = f.read()
        assert content == expected_file_content


@pytest.mark.asyncio
async def test_failed_local_replace_preserves_previous_bytes(tmp_path: Path) -> None:
    storage = FileServiceLocal(base_dir=tmp_path)
    await storage.upload_bytes(b"original", "archive.omex")
    dest = tmp_path / "archive.omex"
    with patch.object(Path, "replace", side_effect=OSError("replace failed")):
        with pytest.raises(OSError, match="replace failed"):
            await storage.upload_bytes(b"replacement", "archive.omex")

    assert dest.read_bytes() == b"original"
    assert list(tmp_path.iterdir()) == [dest]
    assert storage.files_written == [dest]


@pytest.mark.skipif(len(get_settings().storage_gcs_credentials_file) == 0,
                    reason="gcs_credentials.json file not supplied")
@pytest.mark.asyncio
async def test_file_service_gcs(file_service_gcs: FileServiceGCS,
                                file_service_gcs_test_base_path: Path,
                                tmp_path: Path) -> None:
    expected_file_content = b"Hello, World!"
    file_service = file_service_gcs

    gcs_path = str(file_service_gcs_test_base_path / "test_file_service_gcs" / f"fname-{uuid.uuid4().hex}.txt")
    orig_file_path = tmp_path / "source.txt"

    with open(orig_file_path, "wb") as f:
        f.write(expected_file_content)

    # upload the file
    absolute_gcs_path = await file_service.upload_file(file_path=orig_file_path, gcs_path=gcs_path)
    assert absolute_gcs_path is not None

    # download the file
    new_file_path = tmp_path / "downloaded.txt"
    await file_service.download_file(gcs_path=gcs_path, file_path=new_file_path)
    assert new_file_path.exists()
    with open(new_file_path, "rb") as f:
        content = f.read()
        assert content == expected_file_content


# --- exists(): only a definite "not found" is False; any other error is raised --- #


@pytest.mark.asyncio
async def test_file_service_local_exists(tmp_path: Path) -> None:
    file_service = FileServiceLocal(base_dir=tmp_path)
    await file_service.upload_bytes(b"x", "verify/omex/a.omex")
    assert await file_service.exists("verify/omex/a.omex") is True
    assert await file_service.exists("verify/omex/b.omex") is False
    # A directory is not a stored object
    assert await file_service.exists("verify/omex") is False


class _FakeAsyncContext:
    def __init__(self, value: object) -> None:
        self.value = value

    async def __aenter__(self) -> object:
        return self.value

    async def __aexit__(self, *exc: object) -> None:
        return None


def _gcs_error(status: int) -> ClientResponseError:
    return ClientResponseError(request_info=MagicMock(), history=(), status=status)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome, expected", [(None, True), (_gcs_error(404), False)])
async def test_gcs_object_exists(outcome: Exception | None, expected: bool) -> None:
    client = MagicMock()
    client.download_metadata = AsyncMock(side_effect=outcome, return_value={"updated": "2026-01-01T00:00:00"})
    with patch("biosim_server.common.storage.gcs_aio.Storage", return_value=_FakeAsyncContext(client)):
        assert await gcs_object_exists("verify/omex/a.omex", token=MagicMock()) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 500, 503])
async def test_gcs_object_exists_raises_other_errors(status: int) -> None:
    client = MagicMock()
    client.download_metadata = AsyncMock(side_effect=_gcs_error(status))
    with patch("biosim_server.common.storage.gcs_aio.Storage", return_value=_FakeAsyncContext(client)):
        with pytest.raises(ClientResponseError):
            await gcs_object_exists("verify/omex/a.omex", token=MagicMock())


def _s3_error(status: int, code: str) -> ClientError:
    return ClientError({
        "Error": {"Code": code, "Message": ""},
        "ResponseMetadata": {"HTTPStatusCode": status, "HTTPHeaders": {}, "HostId": "", "RequestId": "", "RetryAttempts": 0},
    }, "HeadObject")


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome, expected", [(None, True), (_s3_error(404, "404"), False)])
async def test_file_service_minio_exists(outcome: Exception | None, expected: bool) -> None:
    s3 = MagicMock()
    s3.head_object = AsyncMock(side_effect=outcome, return_value={})
    file_service = FileServiceMinio()
    with patch.object(file_service, "_client", return_value=_FakeAsyncContext(s3)):
        assert await file_service.exists("verify/omex/a.omex") is expected
    s3.head_object.assert_awaited_once_with(Bucket=get_settings().storage_bucket, Key="verify/omex/a.omex")


@pytest.mark.asyncio
@pytest.mark.parametrize("status, code", [(403, "403"), (500, "InternalError"), (503, "SlowDown")])
async def test_file_service_minio_exists_raises_other_errors(status: int, code: str) -> None:
    s3 = MagicMock()
    s3.head_object = AsyncMock(side_effect=_s3_error(status, code))
    file_service = FileServiceMinio()
    with patch.object(file_service, "_client", return_value=_FakeAsyncContext(s3)):
        with pytest.raises(ClientError):
            await file_service.exists("verify/omex/a.omex")
