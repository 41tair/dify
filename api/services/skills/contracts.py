"""Shared Skill input rules, failures and detached catalog records."""

import posixpath
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

from domain.skills import SkillFileKind, SkillFileStorage, SkillIdentity

_MAX_TAGS = 5
_MAX_TAG_LENGTH = 32


class SkillServiceErrorCode(StrEnum):
    SKILL_NOT_FOUND = "skill_not_found"
    SKILL_VERSION_NOT_FOUND = "skill_version_not_found"
    SKILL_CONFLICT = "skill_conflict"
    SKILL_NAME_CONFLICT = "skill_name_conflict"
    SKILL_NAME_MISMATCH = "skill_name_mismatch"
    MISSING_SKILL_MD = "missing_skill_md"
    INVALID_SKILL_MD = "invalid_skill_md"
    MISSING_SKILL_NAME = "missing_skill_name"
    INVALID_SKILL_NAME = "invalid_skill_name"
    MISSING_SKILL_DESCRIPTION = "missing_skill_description"
    INVALID_SKILL_DESCRIPTION = "invalid_skill_description"
    INVALID_SKILL_PACKAGE = "invalid_skill_package"
    ARCHIVE_TOO_LARGE = "archive_too_large"
    SKILL_TOO_LARGE = "skill_too_large"
    TOO_MANY_FILES = "too_many_files"
    DUPLICATE_FILE_PATH = "duplicate_file_path"
    FILE_PATH_CONFLICT = "file_path_conflict"
    INVALID_SKILL_FILE = "invalid_skill_file"


class SkillErrorDetail(StrEnum):
    """Keys of ``SkillManagementServiceError.details`` that callers read back."""

    SKILL_ID = "skill_id"
    NAME = "name"


class SkillManagementServiceError(Exception):
    """Skill operation failure mapped to HTTP status at controller boundaries."""

    code: str
    message: str
    status_code: int
    details: dict[str, Any]

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details or {}


@dataclass(frozen=True, slots=True)
class SkillArchive:
    filename: str
    mime_type: str
    payload: bytes


@dataclass(frozen=True, slots=True)
class SkillFileContent:
    filename: str
    path: str
    mime_type: str
    payload: bytes
    content: str | None
    size: int
    hash: str


def normalize_skill_file_path(path: str) -> str:
    """Return a safe archive-relative file path."""
    normalized = posixpath.normpath(path.strip().replace("\\", "/"))
    if normalized in {"", ".", ".."} or normalized.startswith("../") or normalized.startswith("/"):
        raise ValueError("skill file path is invalid")
    if "\x00" in normalized or any(ord(ch) < 0x20 for ch in normalized):
        raise ValueError("skill file path contains control characters")
    return normalized


def normalize_tags(tags: list[str]) -> list[str]:
    """Trim and deduplicate tags for both filtering and editing, rejecting more than five."""
    normalized: list[str] = []
    seen: set[str] = set()
    for tag in tags:
        value = tag.strip()[:_MAX_TAG_LENGTH]
        key = value.casefold()
        if value and key not in seen:
            normalized.append(value)
            seen.add(key)
    if len(normalized) > _MAX_TAGS:
        raise SkillManagementServiceError("too_many_tags", "skill supports at most 5 tags")
    return normalized


@dataclass(frozen=True, slots=True)
class DraftFile:
    path: str
    kind: SkillFileKind
    storage: SkillFileStorage | None
    mime_type: str | None
    content_text: str | None
    tool_file_id: str | None
    size: int | None
    hash: str | None = None


@dataclass(frozen=True, slots=True)
class Draft:
    identity: SkillIdentity
    files: tuple[DraftFile, ...]


@dataclass(frozen=True, slots=True)
class Publication:
    """The selected immutable version. Older manifests require name recovery from the archive."""

    name: str | None
    file_id: str
    version_number: int


@dataclass(frozen=True, slots=True)
class BoundSkill:
    metadata: dict[str, Any]
    legacy_archive_id: str | None


class SkillFileReader(Protocol):
    def __call__(self, *, tenant_id: str, file_id: str, draft: bool = False) -> bytes:
        """Read a workspace-owned ToolFile, distinguishing missing drafts from missing archives."""
        ...


class SkillSource(Protocol):
    """Detach an owned draft or published version, releasing SQL before file access."""

    def draft(self, *, tenant_id: str, skill_id: str) -> Draft: ...
    def publication(self, *, tenant_id: str, skill_id: str, version_id: str | None) -> Publication: ...
