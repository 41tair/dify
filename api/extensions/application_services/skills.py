"""Compose workspace Skill catalog and archive use cases."""

from collections.abc import Callable

from sqlalchemy.orm import Session

from adapters.files.tool_file_manager import ToolFileManager
from adapters.skill_authoring import SkillModelPlanner
from adapters.skills import SkillFiles, SkillUploadCleanup, skill_archive_codec
from configs import dify_config
from constants import BYTES_PER_MIB
from extensions.ext_storage import storage
from libs.archive_writer import ArchiveLimits
from repositories.skills.catalog import SkillCatalogRepository
from repositories.skills.editor import SkillEditorRepository
from services.file_upload_policy import is_file_size_within_limit
from services.skills.assistant import SkillAssistant
from services.skills.reads import SkillReads
from services.skills.writes import SkillWrites


def build_skill_reads(*, database_client: Callable[[], Session]) -> SkillReads:
    """Bind the same workspace sessions to catalog lookups and file authorization."""
    return SkillReads(
        catalog=SkillCatalogRepository(database_client),
        codec=skill_archive_codec(),
        read_file=SkillFiles(database_client, lambda key: storage.load_once(key)),
    )


def skill_upload_limits() -> ArchiveLimits:
    """Read the configured package limits for folder validation and HTTP admission."""
    return ArchiveLimits(
        max_entries=dify_config.SKILL_PACKAGE_MAX_ENTRIES,
        max_bytes=dify_config.UPLOAD_SKILL_FILE_SIZE_LIMIT * BYTES_PER_MIB,
    )


def build_skill_writes(*, database_client: Callable[[], Session], reads: SkillReads) -> SkillWrites:
    """Use one catalog, file reader and codec for preview, export, restore and publication."""
    return SkillWrites(
        editor=SkillEditorRepository(database_client, reads.codec),
        catalog=reads.catalog,
        codec=reads.codec,
        max_archive_bytes=lambda: skill_upload_limits().max_bytes,
        uploads=ToolFileManager(sessions=database_client),
        read_file=reads.read_file,
        discard=SkillUploadCleanup(database_client, lambda key: storage.delete(key)),
        accepts_size=lambda extension, size: is_file_size_within_limit(extension=extension, file_size=size),
    )


def build_skill_assistant(*, writes: SkillWrites) -> SkillAssistant:
    """Bind model planning and the same draft edit capability used by the workspace editor."""
    return SkillAssistant(writes.editor, SkillModelPlanner(writes.read_file))
