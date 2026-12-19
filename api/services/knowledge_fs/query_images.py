"""Validation and bounded loading for KnowledgeFS query-image UploadFile references."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.orm import Session

from adapters.files.access import DatabaseFileAccessController
from configs import dify_config
from core.db.session_factory import session_factory
from enums.creator import CreatorUserRole
from graphon.file import File, FileTransferMethod, FileType
from models.enums import ApiTokenType
from models.model import ApiToken, UploadFile
from runtime_contracts.file_reference import parse_file_reference
from services.knowledge_fs.errors import (
    QUERY_IMAGE_MAX_COUNT,
    QUERY_IMAGE_MAX_TOTAL_BYTES,
    KnowledgeFSQueryImageError,
    KnowledgeFSWorkflowQueryImageReference,
)
from services.knowledge_fs.image_contracts import WorkflowQueryImageGrant

QUERY_IMAGE_MAX_BYTES = 10 * 1024 * 1024
QUERY_IMAGE_MIME_TYPES = frozenset({"image/gif", "image/jpeg", "image/png", "image/webp"})
DATASET_API_KEY_SUBJECT_PREFIX = "dify-dataset-api-key:"
WORKFLOW_QUERY_IMAGE_GRANT_TTL_SECONDS = 5 * 60
_WORKFLOW_QUERY_IMAGE_GRANT_DOMAIN = b"knowledge-fs-workflow-query-image-v1"
_WORKFLOW_QUERY_IMAGE_GRANT_VERSION = 1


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


def issue_workflow_query_image_reference(
    *,
    app_id: str,
    file: File,
    tenant_id: str,
    now: int | None = None,
) -> KnowledgeFSWorkflowQueryImageReference:
    """Authorize one graph file before an app-scoped KnowledgeFS request.

    The current workflow file-access scope remains authoritative.  The short-lived grant lets the
    inner storage endpoint prove that this exact file was selected by an authorized workflow run;
    KnowledgeFS never receives Dify storage keys or a tenant-wide file capability.
    """

    normalized_app_id = app_id.strip()
    normalized_tenant_id = tenant_id.strip()
    if not normalized_app_id or not normalized_tenant_id:
        raise KnowledgeFSQueryImageError("QUERY_IMAGE_CONTEXT_INVALID", "Workflow query image context is invalid")
    if file.type is not FileType.IMAGE:
        raise KnowledgeFSQueryImageError("QUERY_IMAGE_MIME_UNSUPPORTED", "Workflow query file must be an image")
    reference = parse_file_reference(file.reference)
    if reference is None:
        raise KnowledgeFSQueryImageError(
            "QUERY_IMAGE_REFERENCE_UNSUPPORTED",
            "Workflow query image must be backed by Dify-managed storage",
        )

    controller = DatabaseFileAccessController()
    file_kind: Literal["tool_file", "upload_file"]
    with session_factory.create_session() as session:
        if file.transfer_method is FileTransferMethod.TOOL_FILE:
            tool_file = controller.get_tool_file(session=session, file_id=reference.record_id)
            file_kind = "tool_file"
            if tool_file is None or tool_file.tenant_id != normalized_tenant_id:
                raise KnowledgeFSQueryImageError("QUERY_IMAGE_NOT_FOUND", "Query image was not found")
            mime_type = _validate_image_metadata(mime_type=tool_file.mimetype, size=tool_file.size)
            byte_size = tool_file.size
        elif file.transfer_method in {
            FileTransferMethod.LOCAL_FILE,
            FileTransferMethod.DATASOURCE_FILE,
            FileTransferMethod.REMOTE_URL,
        }:
            upload_file = controller.get_upload_file(session=session, file_id=reference.record_id)
            file_kind = "upload_file"
            if upload_file is None or upload_file.tenant_id != normalized_tenant_id:
                raise KnowledgeFSQueryImageError("QUERY_IMAGE_NOT_FOUND", "Query image was not found")
            mime_type = _validate_image_metadata(mime_type=upload_file.mime_type, size=upload_file.size)
            byte_size = upload_file.size
        else:  # pragma: no cover - FileTransferMethod is exhaustive, retained for forward compatibility.
            raise KnowledgeFSQueryImageError(
                "QUERY_IMAGE_REFERENCE_UNSUPPORTED",
                "Workflow query image transfer method is not supported",
            )

    issued_at = int(time.time()) if now is None else now
    grant = WorkflowQueryImageGrant(
        expires_at=issued_at + WORKFLOW_QUERY_IMAGE_GRANT_TTL_SECONDS,
        file_id=reference.record_id,
        file_kind=file_kind,
        subject_id=f"dify-app:{normalized_app_id}",
        tenant_id=normalized_tenant_id,
    )
    return KnowledgeFSWorkflowQueryImageReference(
        access_grant=_encode_workflow_query_image_grant(grant),
        # The existing wire name remains uploadFileId for compatibility.  The signed grant carries
        # the authoritative backing kind, so tool files cannot be confused with UploadFile rows.
        upload_file_id=reference.record_id,
        byte_size=byte_size,
        mime_type=mime_type,
    )


def normalized_reference_ids(upload_file_ids: Sequence[str]) -> list[str]:
    normalized = [str(value).strip() for value in upload_file_ids]
    if len(normalized) > QUERY_IMAGE_MAX_COUNT:
        raise KnowledgeFSQueryImageError(
            "QUERY_IMAGE_COUNT_EXCEEDED", f"queryImages exceeds max count {QUERY_IMAGE_MAX_COUNT}"
        )
    if any(not value for value in normalized):
        raise KnowledgeFSQueryImageError("QUERY_IMAGE_REFERENCE_INVALID", "Query image reference is invalid")
    if len(set(normalized)) != len(normalized):
        raise KnowledgeFSQueryImageError(
            "QUERY_IMAGE_REFERENCE_DUPLICATE", "queryImages must not contain duplicate uploadFileId values"
        )
    return normalized


def image_actor(account_id: str) -> tuple[CreatorUserRole, str]:
    if account_id.startswith(DATASET_API_KEY_SUBJECT_PREFIX):
        try:
            token_id = str(UUID(account_id.removeprefix(DATASET_API_KEY_SUBJECT_PREFIX)))
        except ValueError as error:
            raise KnowledgeFSQueryImageError("QUERY_IMAGE_NOT_FOUND", "Query image was not found") from error
        return CreatorUserRole.DATASET_API_KEY, token_id
    return CreatorUserRole.ACCOUNT, account_id


def assert_active_service_image_actor(session: Session, *, tenant_id: str, account_id: str) -> None:
    role, actor_id = image_actor(account_id)
    if role is not CreatorUserRole.DATASET_API_KEY:
        return
    # Dataset credentials are revoked by deleting ApiToken. Recheck at admission and at byte
    # loading so a previously admitted capability never resurrects a removed credential.
    token_id = session.scalar(
        sa.select(ApiToken.id).where(
            ApiToken.id == actor_id,
            ApiToken.tenant_id == tenant_id,
            ApiToken.type == ApiTokenType.DATASET,
        )
    )
    if token_id is None:
        raise KnowledgeFSQueryImageError("QUERY_IMAGE_NOT_FOUND", "Query image was not found")


def assert_actor_owned(upload_file: UploadFile, *, account_id: str) -> None:
    role, actor_id = image_actor(account_id)
    if upload_file.created_by_role != role or upload_file.created_by != actor_id:
        # Deliberately use the same not-found result as an unknown id to avoid disclosing foreign files.
        raise KnowledgeFSQueryImageError("QUERY_IMAGE_NOT_FOUND", "Query image was not found")


def validated_image_mime_type(upload_file: UploadFile) -> str:
    return _validate_image_metadata(mime_type=upload_file.mime_type, size=upload_file.size)


def _validate_image_metadata(*, mime_type: str | None, size: int) -> str:
    mime_type = (mime_type or "").split(";", 1)[0].strip().lower()
    if mime_type not in QUERY_IMAGE_MIME_TYPES:
        raise KnowledgeFSQueryImageError("QUERY_IMAGE_MIME_UNSUPPORTED", "Query image MIME type is not supported")
    if size < 1:
        raise KnowledgeFSQueryImageError("QUERY_IMAGE_EMPTY", "Query image is empty")
    if size > QUERY_IMAGE_MAX_BYTES:
        raise KnowledgeFSQueryImageError(
            "QUERY_IMAGE_TOO_LARGE", f"Query image exceeds max bytes {QUERY_IMAGE_MAX_BYTES}"
        )
    return mime_type


def _encode_workflow_query_image_grant(grant: WorkflowQueryImageGrant) -> str:
    payload = json.dumps(
        {
            "exp": grant.expires_at,
            "fileId": grant.file_id,
            "fileKind": grant.file_kind,
            "subjectId": grant.subject_id,
            "tenantId": grant.tenant_id,
            "v": _WORKFLOW_QUERY_IMAGE_GRANT_VERSION,
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    encoded_payload = _base64url_encode(payload)
    signature = hmac.new(
        dify_config.SECRET_KEY.encode(),
        _WORKFLOW_QUERY_IMAGE_GRANT_DOMAIN + b"." + encoded_payload.encode(),
        hashlib.sha256,
    ).digest()
    return f"{encoded_payload}.{_base64url_encode(signature)}"


def decode_workflow_query_image_grant(
    value: str,
    *,
    expected_file_id: str,
    expected_subject_id: str | None,
    expected_tenant_id: str,
) -> WorkflowQueryImageGrant:
    """Verify a signed, unexpired grant against the exact tenant, subject and file or reject it."""
    if not expected_subject_id or len(value) > 2_048:
        raise KnowledgeFSQueryImageError("QUERY_IMAGE_GRANT_INVALID", "Workflow query image grant is invalid")
    try:
        encoded_payload, encoded_signature = value.split(".", 1)
        payload = _base64url_decode(encoded_payload)
        signature = _base64url_decode(encoded_signature)
        expected_signature = hmac.new(
            dify_config.SECRET_KEY.encode(),
            _WORKFLOW_QUERY_IMAGE_GRANT_DOMAIN + b"." + encoded_payload.encode(),
            hashlib.sha256,
        ).digest()
        if not hmac.compare_digest(signature, expected_signature):
            raise ValueError("signature mismatch")
        raw = json.loads(payload)
        if not isinstance(raw, dict):
            raise ValueError("payload must be an object")
        grant = WorkflowQueryImageGrant(
            expires_at=int(raw["exp"]),
            file_id=str(raw["fileId"]),
            file_kind=raw["fileKind"],
            subject_id=str(raw["subjectId"]),
            tenant_id=str(raw["tenantId"]),
        )
        if raw.get("v") != _WORKFLOW_QUERY_IMAGE_GRANT_VERSION or grant.file_kind not in {
            "tool_file",
            "upload_file",
        }:
            raise ValueError("unsupported grant")
    except (KeyError, TypeError, ValueError) as exc:
        raise KnowledgeFSQueryImageError("QUERY_IMAGE_GRANT_INVALID", "Workflow query image grant is invalid") from exc
    if grant.expires_at <= int(time.time()):
        raise KnowledgeFSQueryImageError("QUERY_IMAGE_GRANT_EXPIRED", "Workflow query image grant has expired")
    if (
        grant.file_id != expected_file_id
        or grant.subject_id != expected_subject_id
        or grant.tenant_id != expected_tenant_id
    ):
        raise KnowledgeFSQueryImageError("QUERY_IMAGE_GRANT_INVALID", "Workflow query image grant is invalid")
    return grant


def _base64url_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


def _base64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _detect_image_mime_type(body: bytes) -> str:
    """Identify supported image bytes or reject an unsupported signature."""
    if body.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if body.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if body.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(body) >= 12 and body.startswith(b"RIFF") and body[8:12] == b"WEBP":
        return "image/webp"
    raise KnowledgeFSQueryImageError("QUERY_IMAGE_CONTENT_UNSUPPORTED", "Query image content is not supported")


__all__ = [
    "QUERY_IMAGE_MAX_BYTES",
    "QUERY_IMAGE_MAX_COUNT",
    "QUERY_IMAGE_MAX_TOTAL_BYTES",
    "QUERY_IMAGE_MIME_TYPES",
    "WORKFLOW_QUERY_IMAGE_GRANT_TTL_SECONDS",
    "KnowledgeFSQueryImageError",
    "KnowledgeFSQueryImageMetadata",
    "KnowledgeFSQueryImagePreview",
    "KnowledgeFSWorkflowQueryImageReference",
    "issue_workflow_query_image_reference",
]
