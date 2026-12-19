"""Issue plugin file URLs without provisioning identities for downloads."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from services.entities.file_request import RequestRequestDownloadFile, RequestRequestUploadFile

if TYPE_CHECKING:
    from services.file_request_service import DownloadFileRequestResult


@dataclass(frozen=True, slots=True)
class PluginDownload:
    filename: str
    mime_type: str | None
    size: int
    download_url: str


class PluginUploadSigner(Protocol):
    def __call__(
        self, *, tenant_id: str, user_id: str, filename: str, mimetype: str, conversation_id: str | None
    ) -> str:
        """Sign the persisted EndUser and optional conversation without an origin or Agent-specific claims."""
        ...


class ScopedDownloads(Protocol):
    def request_download(
        self, *, tenant_id: str, user_id: str, user_from: str, invoke_from: str, file_mapping: Mapping[str, object]
    ) -> DownloadFileRequestResult:
        """Authorize the exact tenant and caller before returning detached signed file metadata."""
        ...


class PluginFileRequests:
    def __init__(
        self,
        *,
        require_tenant: Callable[[str], str],
        sign_upload: PluginUploadSigner,
        downloads: ScopedDownloads,
        bind_uri: Callable[[str, bool], str],
    ) -> None:
        """Bind the same tenant lookup and scoped file runtime as the other inner callers."""
        self._require_tenant = require_tenant
        self._sign_upload = sign_upload
        self._downloads = downloads
        self._bind_uri = bind_uri

    def upload(self, tenant_id: str, user_id: str, payload: RequestRequestUploadFile) -> str:
        """Sign for the already admitted EndUser and return an internal URL without checking identity twice."""
        uri = self._sign_upload(
            filename=payload.filename,
            mimetype=payload.mimetype,
            tenant_id=tenant_id,
            user_id=user_id,
            conversation_id=payload.conversation_id,
        )
        return self._bind_uri(uri, False)

    def download(self, payload: RequestRequestDownloadFile) -> PluginDownload:
        """Check the tenant before accessing the file. Keep the original owner and propagate access failures."""
        tenant_id = self._require_tenant(payload.tenant_id)
        result = self._downloads.request_download(
            tenant_id=tenant_id,
            user_id=payload.user_id,
            user_from=payload.user_from,
            invoke_from=payload.invoke_from,
            file_mapping=payload.file.model_dump(mode="python", exclude_none=True),
        )
        return PluginDownload(
            filename=result.filename,
            mime_type=result.mime_type,
            size=result.size,
            download_url=self._bind_uri(result.download_uri, payload.for_external),
        )
