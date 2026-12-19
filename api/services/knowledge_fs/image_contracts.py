"""Trusted KnowledgeFS file identities, storage records and resolved image bytes."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class WorkflowQueryImageGrant:
    expires_at: int
    file_id: str
    file_kind: Literal["tool_file", "upload_file"]
    subject_id: str
    tenant_id: str


@dataclass(frozen=True, slots=True)
class QueryImageRecord:
    key: str
    mime_type: str
    size: int


@dataclass(frozen=True, slots=True)
class KnowledgeFSResolvedQueryImage:
    upload_file_id: str
    byte_size: int
    mime_type: str
    body: bytes
    sha256: str


@dataclass(frozen=True)
class KnowledgeFSResolvedRemoteImage:
    byte_size: int
    mime_type: str
    body: bytes
    sha256: str


@dataclass(frozen=True, slots=True)
class ServiceImageRecord:
    tenant_id: str
    api_token_id: str
    key: str
    name: str
    extension: str
    mime_type: str
    size: int
    digest: str
    storage_type: str


@dataclass(frozen=True)
class KnowledgeFSQueryImageMetadata:
    upload_file_id: str
    byte_size: int
    mime_type: str


@dataclass(frozen=True)
class KnowledgeFSQueryImagePreview:
    """Display metadata and a short-lived signed URL for one persisted query-image reference."""

    upload_file_id: str
    name: str
    mime_type: str | None
    byte_size: int
    preview_url: str


@dataclass(frozen=True, slots=True)
class IncomingImage:
    filename: str | None
    mimetype: str | None
    read: Callable[[int], bytes]
