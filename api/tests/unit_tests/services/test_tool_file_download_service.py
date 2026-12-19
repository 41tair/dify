from pathlib import Path
from typing import Never

import pytest
from sqlalchemy import Engine, event
from sqlalchemy.orm import Session, sessionmaker

from adapters.files.signature import sign_preview_query, verify_tool_file_signature
from extensions.ext_storage import Storage
from extensions.storage.opendal_storage import OpenDALStorage
from models.tools import ToolFile
from repositories.file.file_grant_repository import FileGrantRepository
from services.errors.file import ToolFileDownloadAccessDeniedError, ToolFileDownloadNotFoundError
from services.tool_file_download_service import ToolFileDownloadService


@pytest.fixture
def storage(tmp_path: Path) -> Storage:
    storage = Storage()
    storage.storage_runner = OpenDALStorage(scheme="fs", root=str(tmp_path))
    return storage


@pytest.fixture
def tool_files(sqlite_session_factory: sessionmaker[Session], storage: Storage) -> FileGrantRepository:
    storage.save("tools/tenant-id/file.txt", b"ab")
    with sqlite_session_factory.begin() as session:
        file = ToolFile(
            user_id="user-id",
            tenant_id="tenant-id",
            conversation_id=None,
            file_key="tools/tenant-id/file.txt",
            mimetype="text/plain",
            name="tool.txt",
            size=2,
        )
        file.id = "file-id"
        session.add(file)
    return FileGrantRepository(session_factory=sqlite_session_factory)


@pytest.fixture
def service(tool_files: FileGrantRepository, storage: Storage) -> ToolFileDownloadService:
    return ToolFileDownloadService(files=tool_files, verify=verify_tool_file_signature, load_stream=storage.load_stream)


def test_invalid_signature_does_not_load_file(service: ToolFileDownloadService, sqlite_engine: Engine) -> None:
    statements: list[tuple[object, ...]] = []

    def record(*args: object) -> None:
        statements.append(args)

    event.listen(sqlite_engine, "before_cursor_execute", record)
    try:
        with pytest.raises(ToolFileDownloadAccessDeniedError):
            service.get_signed_file(file_id="file-id", timestamp="1", nonce="nonce", sign="invalid")
        assert not statements
    finally:
        event.remove(sqlite_engine, "before_cursor_execute", record)


def test_missing_file_is_reported_after_signature_validation(service: ToolFileDownloadService) -> None:
    with pytest.raises(ToolFileDownloadNotFoundError):
        service.get_signed_file(file_id="missing", **sign_preview_query("file-preview|missing"))


def test_signed_file_returns_stream_and_metadata(service: ToolFileDownloadService) -> None:
    result = service.get_signed_file(file_id="file-id", **sign_preview_query("file-preview|file-id"))
    assert b"".join(result.content) == b"ab"
    assert result.mime_type == "text/plain"
    assert result.filename == "tool.txt"
    assert result.size == 2


def test_source_error_is_not_converted(tool_files: FileGrantRepository) -> None:
    def unavailable(key: str) -> Never:
        raise OSError(key)

    service = ToolFileDownloadService(files=tool_files, verify=verify_tool_file_signature, load_stream=unavailable)
    with pytest.raises(OSError, match="tools/tenant-id/file.txt"):
        service.get_signed_file(file_id="file-id", **sign_preview_query("file-preview|file-id"))
