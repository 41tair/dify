"""The uploaded files that KnowledgeFS query images name, read and marked used in one session."""

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from enums.creator import CreatorUserRole
from graphon.file import helpers as file_helpers
from libs.datetime_utils import naive_utc_now
from models import ToolFile
from repositories.file.upload_file_repository import get_upload_files_in_session
from services.knowledge_fs.errors import QUERY_IMAGE_MAX_TOTAL_BYTES, KnowledgeFSQueryImageError
from services.knowledge_fs.image_contracts import QueryImageRecord, WorkflowQueryImageGrant
from services.knowledge_fs.query_images import (
    KnowledgeFSQueryImageMetadata,
    KnowledgeFSQueryImagePreview,
    _validate_image_metadata,
    assert_active_service_image_actor,
    assert_actor_owned,
    image_actor,
    normalized_reference_ids,
    validated_image_mime_type,
)


class SQLAlchemyQueryImageFileRepository:
    """Query-image files of a workspace, each call in its own session from ``session_maker``."""

    def __init__(self, *, session_maker: sessionmaker[Session]) -> None:
        self._session_maker = session_maker

    def image_record(self, *, tenant_id: str, file_id: str, owner: str | WorkflowQueryImageGrant) -> QueryImageRecord:
        """Read one tenant file in a short session, rechecking account or service ownership.

        Only verified workflow grants can select tool files.
        Missing and foreign files have the same public error. No stream is opened here.
        """
        with self._session_maker() as session:
            if isinstance(owner, str):
                assert_active_service_image_actor(session, tenant_id=tenant_id, account_id=owner)
            elif owner.tenant_id != tenant_id or owner.file_id != file_id:
                raise KnowledgeFSQueryImageError("QUERY_IMAGE_NOT_FOUND", "Query image was not found")
            elif owner.file_kind == "tool_file":
                tool = session.scalar(select(ToolFile).where(ToolFile.id == file_id, ToolFile.tenant_id == tenant_id))
                if tool is None:
                    raise KnowledgeFSQueryImageError("QUERY_IMAGE_NOT_FOUND", "Query image was not found")
                return QueryImageRecord(
                    key=tool.file_key,
                    mime_type=_validate_image_metadata(mime_type=tool.mimetype, size=tool.size),
                    size=tool.size,
                )
            lookup_id = file_id.strip() if isinstance(owner, str) else file_id
            upload = get_upload_files_in_session(session, tenant_id=tenant_id, upload_file_ids=[lookup_id]).get(file_id)
            if upload is None or upload.tenant_id != tenant_id:
                raise KnowledgeFSQueryImageError("QUERY_IMAGE_NOT_FOUND", "Query image was not found")
            if isinstance(owner, str):
                assert_actor_owned(upload, account_id=owner)
            return QueryImageRecord(key=upload.key, mime_type=validated_image_mime_type(upload), size=upload.size)

    def check_references(
        self, *, tenant_id: str, account_id: str, upload_file_ids: Sequence[str], mark_used: bool
    ) -> list[KnowledgeFSQueryImageMetadata]:
        """Validate tenant/actor ownership and static bounds in one database round trip.

        The files are read, and marked used when ``mark_used`` is set, in one session.
        """

        normalized_ids = normalized_reference_ids(upload_file_ids)
        if not normalized_ids:
            return []

        with self._session_maker() as session:
            assert_active_service_image_actor(session, tenant_id=tenant_id, account_id=account_id)
            files_by_id = get_upload_files_in_session(session, tenant_id=tenant_id, upload_file_ids=normalized_ids)
            result: list[KnowledgeFSQueryImageMetadata] = []
            total_bytes = 0
            for upload_file_id in normalized_ids:
                upload_file = files_by_id.get(upload_file_id)
                if upload_file is None or upload_file.tenant_id != tenant_id:
                    raise KnowledgeFSQueryImageError("QUERY_IMAGE_NOT_FOUND", "Query image was not found")
                assert_actor_owned(upload_file, account_id=account_id)
                mime_type = validated_image_mime_type(upload_file)
                total_bytes += upload_file.size
                result.append(
                    KnowledgeFSQueryImageMetadata(
                        upload_file_id=upload_file_id,
                        byte_size=upload_file.size,
                        mime_type=mime_type,
                    )
                )
                if mark_used:
                    upload_file.used = True
                    upload_file.used_by = image_actor(account_id)[1]
                    upload_file.used_at = naive_utc_now()

            if total_bytes > QUERY_IMAGE_MAX_TOTAL_BYTES:
                raise KnowledgeFSQueryImageError(
                    "QUERY_IMAGE_TOTAL_TOO_LARGE",
                    f"Query images exceed aggregate max bytes {QUERY_IMAGE_MAX_TOTAL_BYTES}",
                )
            if mark_used:
                session.commit()
            return result

    def load_previews(
        self, *, tenant_id: str, account_id: str, upload_file_ids: Sequence[str]
    ) -> dict[str, KnowledgeFSQueryImagePreview]:
        """Resolve preview URLs for the query images a persisted run was asked with.

        Only files the acting account still owns are returned, mirroring the write-side ownership
        rule; a reference whose file was deleted since is simply absent so history can render a
        placeholder instead of failing.
        """

        unique_ids = list(dict.fromkeys(str(value).strip() for value in upload_file_ids if str(value).strip()))
        if not unique_ids:
            return {}

        with self._session_maker() as session:
            files_by_id = get_upload_files_in_session(session, tenant_id=tenant_id, upload_file_ids=unique_ids)
            previews: dict[str, KnowledgeFSQueryImagePreview] = {}
            for upload_file_id in unique_ids:
                upload_file = files_by_id.get(upload_file_id)
                if (
                    upload_file is None
                    or upload_file.created_by_role != CreatorUserRole.ACCOUNT
                    or upload_file.created_by != account_id
                ):
                    continue
                previews[upload_file_id] = KnowledgeFSQueryImagePreview(
                    upload_file_id=upload_file_id,
                    name=upload_file.name,
                    mime_type=upload_file.mime_type,
                    byte_size=upload_file.size,
                    preview_url=file_helpers.get_signed_file_url(upload_file_id=upload_file_id),
                )
            return previews
