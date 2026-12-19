"""Resolve Skill file references in the workspace before opening object storage."""

from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from configs import dify_config
from repositories.file.tool_file_repository import discard_tool_files, read_tool_file_key
from services.entities.file_access import StoredToolFile
from services.skills.archives import SkillArchiveCodec
from services.skills.contracts import SkillManagementServiceError


def skill_archive_codec() -> SkillArchiveCodec:
    """Capture the current package limits for the editor and runtime."""
    return SkillArchiveCodec(dify_config.SKILL_PACKAGE_MAX_ENTRIES, dify_config.SKILL_PACKAGE_MAX_UNCOMPRESSED_BYTES)


@dataclass(frozen=True, slots=True)
class SkillFiles:
    sessions: Callable[[], Session]
    load: Callable[[str], bytes]

    def __call__(self, *, tenant_id: str, file_id: str, draft: bool = False) -> bytes:
        """Load a scoped payload after closing SQL, preserving distinct draft and archive failures."""
        key = read_tool_file_key(self.sessions, tenant_id=tenant_id, file_id=file_id)
        try:
            if key is None:
                raise FileNotFoundError
            return self.load(key)
        except (OSError, SQLAlchemyError) as exc:
            if draft:
                raise SkillManagementServiceError(
                    "skill_file_payload_missing", "skill file payload is missing", status_code=404
                ) from exc
            raise SkillManagementServiceError(
                "skill_archive_missing", "skill archive is missing", status_code=404
            ) from exc


@dataclass(frozen=True, slots=True)
class SkillUploadCleanup:
    sessions: Callable[[], Session]
    delete_object: Callable[[str], None]

    def __call__(self, *, tenant_id: str, files: list[StoredToolFile]) -> None:
        """Delete new objects after a rollback, then drop the same tenant's ToolFile rows."""
        for file in files:
            if file.tenant_id == tenant_id:
                with suppress(FileNotFoundError):
                    self.delete_object(file.file_key)
        discard_tool_files(
            self.sessions, tenant_id=tenant_id, file_ids=[file.id for file in files if file.tenant_id == tenant_id]
        )
