"""Resolve one trusted query-image reference before reading bounded storage bytes."""

import hashlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from services.knowledge_fs.errors import KnowledgeFSQueryImageError
from services.knowledge_fs.image_contracts import (
    KnowledgeFSResolvedQueryImage,
    QueryImageRecord,
    WorkflowQueryImageGrant,
)
from services.knowledge_fs.image_validation import DATASET_API_KEY_SUBJECT_PREFIX


class VerifyGrant(Protocol):
    def __call__(
        self, value: str, *, expected_file_id: str, expected_subject_id: str, expected_tenant_id: str
    ) -> WorkflowQueryImageGrant:
        """Authenticate and expire grants before using the signed backing file kind."""
        ...


class QueryImageFiles(Protocol):
    def image_record(self, *, tenant_id: str, file_id: str, owner: str | WorkflowQueryImageGrant) -> QueryImageRecord:
        """Return a detached owner-checked record. Only verified grants may omit the account."""
        ...


@dataclass(frozen=True, slots=True)
class QueryImageService:
    """Resolve a tenant-scoped record before opening its bounded storage stream."""

    files: QueryImageFiles
    open_stream: Callable[[str], Iterable[bytes]]
    verify_grant: VerifyGrant
    detect_mime: Callable[[bytes], str]
    max_bytes: int

    def load(
        self, *, tenant_id: str, upload_file_id: str, subject_id: str, access_grant: str | None
    ) -> KnowledgeFSResolvedQueryImage:
        """Check the subject or grant before opening a stream. Never fall back from an invalid grant."""
        if access_grant is not None and (not access_grant or len(access_grant) > 2048):
            raise KnowledgeFSQueryImageError("QUERY_IMAGE_GRANT_INVALID", "Workflow query image grant is invalid")
        if not upload_file_id.strip():
            raise KnowledgeFSQueryImageError("QUERY_IMAGE_REFERENCE_INVALID", "Query image reference is invalid")
        owner: str | WorkflowQueryImageGrant
        if access_grant:
            owner = self.verify_grant(
                access_grant,
                expected_file_id=upload_file_id,
                expected_subject_id=subject_id,
                expected_tenant_id=tenant_id,
            )
        else:
            owner = subject_id.strip()
            if owner.startswith("dify-account:"):
                owner = owner.removeprefix("dify-account:").strip()
                # An account subject cannot switch to a service principal by nesting prefixes.
                if owner.startswith(DATASET_API_KEY_SUBJECT_PREFIX):
                    raise KnowledgeFSQueryImageError("QUERY_IMAGE_NOT_FOUND", "Query image was not found")
            if not owner:
                raise KnowledgeFSQueryImageError("QUERY_IMAGE_SUBJECT_INVALID", "Query image subject is invalid")
            upload_file_id = upload_file_id.strip()
        record = self.files.image_record(tenant_id=tenant_id, file_id=upload_file_id, owner=owner)
        body = self._load_bounded_body(object_key=record.key, expected_size=record.size)
        if not body:
            raise KnowledgeFSQueryImageError("QUERY_IMAGE_EMPTY", "Query image is empty")
        detected_mime_type = self.detect_mime(body)
        if detected_mime_type != record.mime_type:
            raise KnowledgeFSQueryImageError(
                "QUERY_IMAGE_MIME_MISMATCH", "Query image content does not match its MIME type"
            )

        return KnowledgeFSResolvedQueryImage(
            upload_file_id=upload_file_id,
            byte_size=len(body),
            mime_type=detected_mime_type,
            body=body,
            sha256=hashlib.sha256(body).hexdigest(),
        )

    def _load_bounded_body(self, *, object_key: str, expected_size: int) -> bytes:
        """Read the exact declared size under the global limit, closing even on overflow."""
        chunks: list[bytes] = []
        total_bytes = 0
        stream = self.open_stream(object_key)
        try:
            for chunk in stream:
                if not isinstance(chunk, (bytes, bytearray, memoryview)):
                    raise KnowledgeFSQueryImageError("QUERY_IMAGE_SIZE_INVALID", "Query image stream is invalid")
                body_chunk = bytes(chunk)
                total_bytes += len(body_chunk)
                if total_bytes > self.max_bytes or total_bytes > expected_size:
                    raise KnowledgeFSQueryImageError(
                        "QUERY_IMAGE_SIZE_INVALID", "Query image size does not match its metadata"
                    )
                chunks.append(body_chunk)
        finally:
            if isinstance(stream, _ClosableStream):
                stream.close()

        if total_bytes != expected_size:
            raise KnowledgeFSQueryImageError("QUERY_IMAGE_SIZE_INVALID", "Query image size does not match its metadata")
        return b"".join(chunks)


@runtime_checkable
class _ClosableStream(Protocol):
    def close(self) -> None: ...
