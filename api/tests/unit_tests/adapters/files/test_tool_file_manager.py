"""Unit tests for ``ToolFileManager`` behavior.

File metadata is persisted through real SQLite-backed sessions. Storage and
remote HTTP remain mocked because they are external I/O boundaries.
"""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy.orm import Session, sessionmaker

import adapters.files.tool_file_manager as tool_file_manager_module
from adapters.files.tool_file_manager import ToolFileManager
from graphon.file import FileTransferMethod
from models.tools import ToolFile


@pytest.fixture
def sqlite_tool_file_session(
    monkeypatch: pytest.MonkeyPatch, sqlite_session_factory: sessionmaker[Session]
) -> Iterator[Session]:
    """Bind manager-owned sessions to the shared full-schema SQLite database."""
    monkeypatch.setattr(tool_file_manager_module.session_factory, "create_session", sqlite_session_factory)
    with sqlite_session_factory() as session:
        yield session


def _tool_file(*, file_key: str = "k1", mimetype: str = "text/plain", name: str = "file.txt") -> ToolFile:
    return ToolFile(
        user_id=str(uuid4()),
        tenant_id=str(uuid4()),
        conversation_id=str(uuid4()),
        file_key=file_key,
        mimetype=mimetype,
        original_url=None,
        name=name,
        size=12,
    )


def test_create_file_by_raw_stores_file_and_persists_record(sqlite_tool_file_session: Session) -> None:
    manager = ToolFileManager()
    user_id = str(uuid4())
    tenant_id = str(uuid4())
    conversation_id = str(uuid4())

    with (
        patch("adapters.files.tool_file_manager.storage") as storage,
        patch("adapters.files.tool_file_manager.guess_extension", return_value=".txt"),
        patch("adapters.files.tool_file_manager.uuid4", return_value=UUID(int=0xABC)),
    ):
        file_model = manager.create_file_by_raw(
            user_id=user_id,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            file_binary=b"hello",
            mimetype="text/plain",
            filename="readme",
        )

    persisted = sqlite_tool_file_session.get(ToolFile, file_model.id)
    assert persisted is not None
    assert persisted.name == "readme.txt"
    assert persisted.file_key == f"tools/{tenant_id}/{UUID(int=0xABC).hex}.txt"
    storage.save.assert_called_once_with(persisted.file_key, b"hello")


def test_create_file_by_raw_prefers_filename_extension_over_mimetype(
    sqlite_tool_file_session: Session,
) -> None:
    manager = ToolFileManager()
    tenant_id = str(uuid4())

    with (
        patch("adapters.files.tool_file_manager.storage") as storage,
        patch("adapters.files.tool_file_manager.uuid4", return_value=UUID(int=0xABC)),
    ):
        file_model = manager.create_file_by_raw(
            user_id=str(uuid4()),
            tenant_id=tenant_id,
            conversation_id=str(uuid4()),
            file_binary=b"docx",
            mimetype="application/octet-stream",
            filename="report.docx",
        )

    persisted = sqlite_tool_file_session.get(ToolFile, file_model.id)
    assert persisted is not None
    assert persisted.name == "report.docx"
    assert persisted.file_key == f"tools/{tenant_id}/{UUID(int=0xABC).hex}.docx"
    storage.save.assert_called_once_with(persisted.file_key, b"docx")


def test_create_file_by_url_downloads_and_persists_record(sqlite_tool_file_session: Session) -> None:
    manager = ToolFileManager()
    tenant_id = str(uuid4())
    response = httpx.Response(
        200,
        content=b"binary",
        headers={"Content-Type": "application/octet-stream"},
        request=httpx.Request("GET", "https://example.com/f.bin"),
    )

    with (
        patch("adapters.files.tool_file_manager.storage") as storage,
        patch("adapters.files.tool_file_manager.uuid4", return_value=UUID(int=0xDEF)),
        patch("adapters.files.tool_file_manager.remote_fetcher.make_request", return_value=response),
    ):
        file_model = manager.create_file_by_url(str(uuid4()), tenant_id, "https://example.com/f.bin", str(uuid4()))

    persisted = sqlite_tool_file_session.get(ToolFile, file_model.id)
    assert persisted is not None
    assert persisted.file_key == f"tools/{tenant_id}/{UUID(int=0xDEF).hex}.bin"
    assert persisted.original_url == "https://example.com/f.bin"
    storage.save.assert_called_once_with(persisted.file_key, b"binary")


def test_create_file_by_url_prefers_url_extension_over_mimetype(
    sqlite_tool_file_session: Session,
) -> None:
    manager = ToolFileManager()
    tenant_id = str(uuid4())
    response = httpx.Response(
        200,
        content=b"docx",
        headers={"Content-Type": "application/octet-stream"},
        request=httpx.Request("GET", "https://example.com/report.docx?download=1"),
    )

    with (
        patch("adapters.files.tool_file_manager.storage") as storage,
        patch("adapters.files.tool_file_manager.uuid4", return_value=UUID(int=0xABC)),
        patch("adapters.files.tool_file_manager.remote_fetcher.make_request", return_value=response),
    ):
        file_model = manager.create_file_by_url(
            str(uuid4()), tenant_id, "https://example.com/report.docx?download=1", str(uuid4())
        )

    persisted = sqlite_tool_file_session.get(ToolFile, file_model.id)
    assert persisted is not None
    assert persisted.file_key == f"tools/{tenant_id}/{UUID(int=0xABC).hex}.docx"
    assert persisted.name == f"{UUID(int=0xABC).hex}.docx"
    storage.save.assert_called_once_with(persisted.file_key, b"docx")


def test_create_file_by_url_raises_on_timeout() -> None:
    manager = ToolFileManager()

    with patch(
        "adapters.files.tool_file_manager.remote_fetcher.make_request",
        side_effect=httpx.TimeoutException("timeout"),
    ):
        with pytest.raises(ValueError, match="timeout when downloading file"):
            manager.create_file_by_url("u1", "t1", "https://example.com/f.bin", "c1")


@pytest.mark.usefixtures("sqlite_tool_file_session")
def test_get_file_generator_returns_none_when_toolfile_missing() -> None:
    stream, tool_file = ToolFileManager().get_file_generator_by_tool_file_id(str(uuid4()))

    assert stream is None
    assert tool_file is None


def test_get_file_generator_returns_stream_when_found(sqlite_tool_file_session: Session) -> None:
    tool_file = _tool_file(file_key="k2", mimetype="image/png", name="image.png")
    sqlite_tool_file_session.add(tool_file)
    sqlite_tool_file_session.commit()

    with patch("adapters.files.tool_file_manager.storage") as storage:
        storage.load_stream.return_value = iter([b"a", b"b"])
        result_stream, result_file = ToolFileManager().get_file_generator_by_tool_file_id(tool_file.id)

    assert result_stream is not None
    assert list(result_stream) == [b"a", b"b"]
    assert result_file is not None
    assert result_file.related_id == tool_file.id
    assert result_file.mime_type == "image/png"
    assert result_file.transfer_method == FileTransferMethod.TOOL_FILE
