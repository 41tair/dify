"""Fetch a validated remote file, persist it for its admitted owner and sign only after publication."""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from services.entities.remote_file import FileInfo
from services.entities.upload_file import FileUploadActor
from services.file_service import FileURLSigner, UploadFileCreator


@dataclass(frozen=True, slots=True)
class RemoteFileInfoResult:
    content_type: str
    content_length: int | None


@dataclass(frozen=True, slots=True)
class RemoteFileUploadResult:
    id: str
    name: str
    size: int
    extension: str
    url: str
    mime_type: str | None
    created_by: str
    created_at: datetime


class RemoteFileError(Exception):
    pass


class RemoteFileInvalidUrlError(RemoteFileError):
    pass


class RemoteFileUrlBlockedError(RemoteFileError):
    pass


class RemoteFileNotFoundError(RemoteFileError):
    pass


class RemoteFileAccessDeniedError(RemoteFileError):
    pass


class RemoteFileUnavailableError(RemoteFileError):
    pass


class RemoteFileInvalidResponseError(RemoteFileError):
    pass


class RemoteFileSource(Protocol):
    def fetch_info(self, *, url: str) -> RemoteFileInfoResult:
        """Return remote metadata or a typed remote error, closing the probe in either case."""
        ...

    def read(self, *, url: str) -> tuple[FileInfo, bytes]:
        """Return bounded content with verified metadata after releasing all HTTP resources."""
        ...


class RemoteFileService:
    def __init__(self, *, files: UploadFileCreator, source: RemoteFileSource, sign_file: FileURLSigner) -> None:
        """Bind storage, reader and signer without acquiring request or database state."""
        self._files = files
        self._source = source
        self._sign_file = sign_file

    def fetch_info(self, *, url: str) -> RemoteFileInfoResult:
        """Probe the supplied URL without persisting a file or resolving a caller."""
        return self._source.fetch_info(url=url)

    def upload_from_url(
        self,
        *,
        url: str,
        actor: FileUploadActor,
        tenant_id: str,
    ) -> RemoteFileUploadResult:
        """Fetch and persist a remote file under an explicitly admitted tenant."""

        file_info, content = self._source.read(url=url)
        upload_file = self._files.upload_file(
            filename=file_info.filename,
            content=content,
            mimetype=file_info.mimetype,
            actor=actor,
            tenant_id=tenant_id,
            source_url=url,
        )
        return RemoteFileUploadResult(
            id=upload_file.id,
            name=upload_file.name,
            size=upload_file.size,
            extension=upload_file.extension,
            url=self._sign_file(upload_file_id=upload_file.id),
            mime_type=upload_file.mime_type,
            created_by=upload_file.created_by,
            created_at=upload_file.created_at,
        )
