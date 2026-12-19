"""Validated Skill package metadata, archive content and validation failures."""

from pydantic import BaseModel, Field, field_validator


class SkillPackageError(Exception):
    """A skill-package validation failure mapped to an HTTP status by the controller."""

    code: str
    message: str
    status_code: int

    def __init__(self, code: str, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


_SKILL_NAME_PATTERN = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
MAX_SKILL_DESCRIPTION_LENGTH = 1024


class _SkillMetadata(BaseModel):
    name: str = Field(min_length=1, max_length=64, pattern=_SKILL_NAME_PATTERN)
    description: str = Field(min_length=1, max_length=MAX_SKILL_DESCRIPTION_LENGTH)

    @field_validator("name", "description", mode="before")
    @classmethod
    def _strip_required_string(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class SkillPackageInspection(_SkillMetadata):
    """Metadata read without rebuilding or fully extracting a Skill archive."""

    uncompressed_size: int = Field(ge=0)


class SkillManifest(_SkillMetadata):
    """Validated metadata extracted from a Skill package."""

    entry_path: str  # path of SKILL.md inside the archive
    files: list[str]  # all (safe) file paths inside the archive
    size: int  # total uncompressed bytes
    hash: str  # sha256 of the archive bytes


class NormalizedSkillPackage(BaseModel):
    """Canonical skill package bytes and metadata ready to store as Agent config."""

    manifest: SkillManifest
    archive_bytes: bytes
