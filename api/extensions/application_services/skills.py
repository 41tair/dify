"""Compose workspace Skill catalog and archive use cases."""

from collections.abc import Callable

from sqlalchemy.orm import Session

from adapters.skills import SkillFiles, skill_archive_codec
from extensions.ext_storage import storage
from repositories.skills.catalog import SkillCatalogRepository
from services.skills.reads import SkillReads


def build_skill_reads(*, database_client: Callable[[], Session]) -> SkillReads:
    """Bind the same workspace sessions to catalog lookups and file authorization."""
    return SkillReads(
        catalog=SkillCatalogRepository(database_client),
        codec=skill_archive_codec(),
        read_file=SkillFiles(database_client, storage.load_once),
    )
