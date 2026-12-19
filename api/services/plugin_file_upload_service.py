"""Application service for signed plugin file uploads."""

from typing import IO, Protocol

from libs.file_utils import read_up_to
from services.entities.file_delivery import PluginFileUploadResult, PluginUploadUserFrom
from services.errors.file import FileTooLargeError, PluginFileUploadAccessDeniedError


class PluginFileUploadOwnerQuery(Protocol):
    def owner_exists(
        self,
        *,
        tenant_id: str,
        user_id: str,
        user_from: PluginUploadUserFrom,
    ) -> bool: ...


class VerifyPluginUpload(Protocol):
    def __call__(
        self,
        *,
        filename: str,
        mimetype: str,
        tenant_id: str,
        user_id: str,
        user_from: PluginUploadUserFrom,
        conversation_id: str | None,
        timestamp: str,
        nonce: str,
        sign: str,
        max_size: int | None,
    ) -> bool:
        """Validate all signed fields and expiry before any owner query or body read."""
        ...


class PluginFileUploadFiles(Protocol):
    def store(
        self,
        *,
        user_id: str,
        tenant_id: str,
        conversation_id: str | None,
        content: bytes,
        mimetype: str,
        filename: str,
    ) -> PluginFileUploadResult: ...


class PluginFileUploadService:
    def __init__(
        self,
        *,
        verify: VerifyPluginUpload,
        owners: PluginFileUploadOwnerQuery,
        files: PluginFileUploadFiles,
    ) -> None:
        self._verify = verify
        self._owners = owners
        self._files = files

    def upload(
        self,
        *,
        stream: IO[bytes],
        filename: str,
        mimetype: str,
        tenant_id: str,
        user_id: str,
        user_from: PluginUploadUserFrom,
        conversation_id: str | None,
        timestamp: str,
        nonce: str,
        sign: str,
        max_size: int | None,
    ) -> PluginFileUploadResult:
        """Verify the ticket and live owner before reading. Store only within the signed byte limit."""
        if not self._verify(
            filename=filename,
            mimetype=mimetype,
            tenant_id=tenant_id,
            user_id=user_id,
            user_from=user_from,
            conversation_id=conversation_id,
            timestamp=timestamp,
            nonce=nonce,
            sign=sign,
            max_size=max_size,
        ):
            raise PluginFileUploadAccessDeniedError

        if not self._owners.owner_exists(
            tenant_id=tenant_id,
            user_id=user_id,
            user_from=user_from,
        ):
            raise PluginFileUploadAccessDeniedError

        if max_size is None:
            content = stream.read()
        else:
            content = read_up_to(stream, max_size + 1)
            if len(content) > max_size:
                raise FileTooLargeError("File size exceeds the signed upload limit.")

        return self._files.store(
            user_id=user_id,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            content=content,
            mimetype=mimetype,
            filename=filename,
        )
