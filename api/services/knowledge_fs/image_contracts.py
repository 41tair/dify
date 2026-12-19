"""Trusted KnowledgeFS file identities, storage records and resolved image bytes."""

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
