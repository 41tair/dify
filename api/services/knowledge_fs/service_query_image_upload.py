"""Dataset API key owned query-image uploads and Service API admission validation."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol
from uuid import uuid4

from libs.file_utils import read_up_to
from services.knowledge_fs.errors import KnowledgeFSProductRequestRejectedError, KnowledgeFSQueryImageError
from services.knowledge_fs.image_contracts import IncomingImage, KnowledgeFSQueryImageMetadata, ServiceImageRecord
from services.knowledge_fs.image_validation import (
    DATASET_API_KEY_SUBJECT_PREFIX,
    QUERY_IMAGE_MAX_BYTES,
    detect_image_mime_type,
    validate_image_metadata,
)
from services.knowledge_fs.service_api_contracts import KnowledgeFSServiceApiProfile

logger = logging.getLogger(__name__)
_IMAGE_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}


class ImageReferences(Protocol):
    def check_references(
        self, *, tenant_id: str, account_id: str, upload_file_ids: Sequence[str], mark_used: bool
    ) -> Sequence[KnowledgeFSQueryImageMetadata]: ...


class ServiceImageFiles(ImageReferences, Protocol):
    def require_service_key(self, *, tenant_id: str, api_token_id: str) -> None: ...
    def save_service_image(self, record: ServiceImageRecord) -> str: ...


class ImageStorage(Protocol):
    def save(self, filename: str, data: bytes) -> None: ...
    def delete(self, filename: str) -> None: ...


def _reject_image(error: KnowledgeFSQueryImageError) -> KnowledgeFSProductRequestRejectedError:
    return KnowledgeFSProductRequestRejectedError(
        status_code=413 if error.code in {"QUERY_IMAGE_TOO_LARGE", "QUERY_IMAGE_TOTAL_TOO_LARGE"} else 422,
        violations=[{"field": ["queryImages"], "type": error.code}],
    )


def validate_service_query_image_references(
    files: ImageReferences,
    *,
    profile: KnowledgeFSServiceApiProfile,
    upload_file_ids: Sequence[str],
) -> None:
    """Bind image admission to the authenticated Dataset API key, never a workspace account."""
    try:
        files.check_references(
            tenant_id=profile.tenant_id,
            account_id=f"{DATASET_API_KEY_SUBJECT_PREFIX}{profile.api_token_id}",
            upload_file_ids=upload_file_ids,
            mark_used=True,
        )
    except KnowledgeFSQueryImageError as error:
        raise _reject_image(error) from error


@dataclass(frozen=True, slots=True)
class ServiceQueryImageUpload:
    files: ServiceImageFiles
    storage: ImageStorage
    storage_type: Callable[[], str]

    def upload(self, *, profile: KnowledgeFSServiceApiProfile, file: IncomingImage | None) -> dict[str, str | int]:
        """Store one bounded, sniffed image with an explicit Dataset API key creator role.

        The controller authorizes the key for the requested control space. This service rechecks
        the credential before reading its file and again when persisting the upload. Storage I/O
        stays outside database transactions, and failed admission removes the new storage object.
        """
        if file is None:
            raise KnowledgeFSProductRequestRejectedError(
                status_code=400, violations=[{"field": ["file"], "type": "missing"}]
            )
        filename = file.filename or "query-image"
        if len(filename) > 200 or any(character in filename for character in ("/", "\\", "\0")):
            raise KnowledgeFSProductRequestRejectedError(
                status_code=422, violations=[{"field": ["file"], "type": "invalid_filename"}]
            )
        try:
            self.files.require_service_key(tenant_id=profile.tenant_id, api_token_id=profile.api_token_id)
            body = read_up_to(file, QUERY_IMAGE_MAX_BYTES + 1)
            mime_type = validate_image_metadata(mime_type=file.mimetype, size=len(body))
            if detect_image_mime_type(body) != mime_type:
                raise KnowledgeFSQueryImageError("QUERY_IMAGE_MIME_MISMATCH", "Query image MIME type does not match")
        except KnowledgeFSQueryImageError as error:
            raise _reject_image(error) from error

        extension = _IMAGE_EXTENSIONS[mime_type]
        key = f"upload_files/{profile.tenant_id}/{uuid4()}.{extension}"
        record = ServiceImageRecord(
            tenant_id=profile.tenant_id,
            api_token_id=profile.api_token_id,
            key=key,
            name=filename,
            size=len(body),
            extension=extension,
            mime_type=mime_type,
            digest=hashlib.sha3_256(body).hexdigest(),
            storage_type=self.storage_type(),
        )
        try:
            self.storage.save(key, body)
            file_id = self.files.save_service_image(record)
        except Exception as error:
            try:
                self.storage.delete(key)
            except Exception:
                logger.exception("Failed to remove unadmitted KnowledgeFS query image %s", key)
            if isinstance(error, KnowledgeFSQueryImageError):
                raise _reject_image(error) from error
            raise
        return {"upload_file_id": file_id, "byte_size": len(body), "mime_type": mime_type}
