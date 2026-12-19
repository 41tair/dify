"""Application service for signed ToolFile downloads."""

from collections.abc import Callable, Iterator
from typing import Protocol

from services.entities.file_delivery import ToolFileDownload
from services.entities.file_grant_entities import FileContentRecord, FileKind
from services.errors.file import ToolFileDownloadAccessDeniedError, ToolFileDownloadNotFoundError


class ToolFileDownloadSource(Protocol):
    def get_content_record(self, *, file_id: str, kind: FileKind) -> FileContentRecord | None:
        """Given a verified ID and kind, return detached metadata or None with no session held."""
        ...


class ToolFileDownloadService:
    def __init__(
        self,
        *,
        files: ToolFileDownloadSource,
        verify: Callable[[str, str, str, str], bool],
        load_stream: Callable[[str], Iterator[bytes]],
    ) -> None:
        """Bind signature, metadata and stream capabilities without opening a file."""
        self._files = files
        self._verify = verify
        self._load_stream = load_stream

    def get_signed_file(
        self,
        *,
        file_id: str,
        timestamp: str,
        nonce: str,
        sign: str,
    ) -> ToolFileDownload:
        """Validate first, then open only a known tool file. Propagate storage and database failures."""
        if not self._verify(file_id, timestamp, nonce, sign):
            raise ToolFileDownloadAccessDeniedError
        file = self._files.get_content_record(file_id=file_id, kind=FileKind.TOOL)
        if file is None:
            raise ToolFileDownloadNotFoundError
        return ToolFileDownload(
            content=self._load_stream(file.storage_key),
            mime_type=file.mime_type,
            filename=file.name,
            size=file.size,
        )
