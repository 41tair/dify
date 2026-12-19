"""Editor inputs and detached values shared with storage and persistence."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from domain.skills import SkillFileKind, SkillFileStorage, SkillIdentity, SkillVersionManifest, validate_skill_name
from services.skills.archives import SKILL_MD as _SKILL_MD
from services.skills.contracts import (
    Draft,
    DraftFile,
    SkillManagementServiceError,
    normalize_skill_file_path,
)

_MAX_FILE_CHECK_ITEMS = 100
_MAX_ASSISTANT_ATTACHMENTS = 10


def is_assistant_writable_path(path: str) -> bool:
    """Restrict already normalized Builder paths to the Skill entry point and resource folders."""
    return (
        path == _SKILL_MD
        or path in {"scripts", "references", "assets"}
        or path.startswith(("scripts/", "references/", "assets/"))
    )


class SkillCreatePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    display_name: str | None = None
    icon: str = "📄"
    description: str = ""
    tags: list[str] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str | None) -> str | None:
        """Validate an explicit name and leave placeholder allocation to the workspace transaction."""
        return validate_skill_name(value) if value is not None else None


class SkillMetadataPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str | None = None
    icon: str | None = None
    tags: list[str] | None = None
    expected_updated_at: int | None = None


class SkillDraftTreeItemPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    kind: SkillFileKind = SkillFileKind.FILE
    storage: SkillFileStorage | None = None
    mime_type: str | None = None
    content: str | None = None
    tool_file_id: str | None = None
    size: int | None = Field(default=None, ge=0)
    hash: str | None = None

    @field_validator("path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        """Normalize supplied draft paths and reject invalid or disallowed locations."""
        return normalize_skill_file_path(value)

    @model_validator(mode="after")
    def _validate_entry(self) -> SkillDraftTreeItemPayload:
        """Clear directory metadata and reject files with missing or incompatible payloads."""
        if self.kind == SkillFileKind.DIRECTORY:
            self.storage = None
            self.mime_type = None
            self.content = None
            self.tool_file_id = None
            self.size = 0
            self.hash = None
            return self

        if self.storage is None:
            self.storage = SkillFileStorage.TOOL_FILE if self.tool_file_id else SkillFileStorage.TEXT
        if self.storage == SkillFileStorage.TEXT:
            if self.content is None:
                raise ValueError("text file content is required")
            if self.tool_file_id is not None:
                raise ValueError("text file must not include tool_file_id")
            self.mime_type = self.mime_type or "text/markdown"
        elif self.storage == SkillFileStorage.TOOL_FILE:
            if self.tool_file_id is None:
                raise ValueError("tool_file draft file requires tool_file_id")
            if self.content is not None:
                raise ValueError("tool_file draft file must not include inline content")
        return self


class SkillDraftTreePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    files: list[SkillDraftTreeItemPayload] = Field(default_factory=list)
    expected_updated_at: int | None = None


class SkillDraftFileOperation(StrEnum):
    UPSERT_TEXT = "upsert_text"
    UPSERT_TOOL_FILE = "upsert_tool_file"
    MKDIR = "mkdir"
    RENAME = "rename"
    DELETE = "delete"


class SkillDraftFileOperationPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation: SkillDraftFileOperation
    path: str
    target_path: str | None = None
    content: str | None = None
    tool_file_id: str | None = None
    mime_type: str | None = None
    size: int | None = Field(default=None, ge=0)
    hash: str | None = None
    expected_updated_at: int | None = None

    @field_validator("path", "target_path")
    @classmethod
    def _validate_path(cls, value: str | None) -> str | None:
        """Normalize supplied draft paths and reject invalid or disallowed locations."""
        return normalize_skill_file_path(value) if value is not None else None

    @model_validator(mode="after")
    def _validate_operation(self) -> SkillDraftFileOperationPayload:
        """Require the inputs for the selected operation before modifying any draft."""
        if self.operation == SkillDraftFileOperation.UPSERT_TEXT and self.content is None:
            raise ValueError("content is required for upsert_text")
        if self.operation == SkillDraftFileOperation.UPSERT_TOOL_FILE and self.tool_file_id is None:
            raise ValueError("tool_file_id is required for upsert_tool_file")
        if self.operation == SkillDraftFileOperation.RENAME:
            if self.target_path is None:
                raise ValueError(f"target_path is required for {self.operation}")
            if self.path == self.target_path:
                raise ValueError("target_path must be different from path")
        return self


class SkillDraftFileCheckItemPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filename: str = Field(min_length=1, max_length=255)
    path: str | None = Field(default=None, description="Target draft path. Defaults to filename.")
    size: int = Field(ge=0)
    mime_type: str | None = Field(default=None, max_length=255)


class SkillDraftFileCheckPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    files: list[SkillDraftFileCheckItemPayload] = Field(default_factory=list, max_length=_MAX_FILE_CHECK_ITEMS)


class SkillPublishPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    publish_note: str = Field(default="", max_length=1024)
    version_name: str | None = Field(default=None, max_length=128)


class SkillImportPayload(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    content: bytes
    filename: str


class SkillOverwritePayload(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True, extra="forbid")

    content: bytes
    expected_updated_at: int | None = None


class SkillRestorePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version_id: str
    publish_note: str = Field(default="", max_length=1024)
    version_name: str | None = Field(default=None, max_length=128)


class SkillVersionUpdatePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    publish_note: str = Field(default="", max_length=1024)
    version_name: str | None = Field(default=None, max_length=128)


class SkillAssistModelPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str = Field(min_length=1, max_length=255)
    model: str = Field(min_length=1, max_length=255)
    plugin_id: str | None = Field(default=None, min_length=1, max_length=255)
    model_settings: dict[str, Any] | None = None


class SkillAssistAttachmentPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool_file_id: str = Field(min_length=1)
    name: str = Field(min_length=1, max_length=255)
    mime_type: str | None = Field(default=None, min_length=1, max_length=255)
    size: int | None = Field(default=None, ge=0)


class SkillAssistHistoryMessagePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["assistant", "user"]
    content: str = Field(min_length=1, max_length=8_000)
    suggested_name: str | None = Field(default=None, max_length=128)
    suggested_display_name: str | None = Field(default=None, max_length=128)


class SkillAssistMessagePayload(BaseModel):
    """One user message and optional uploaded context for the Skill Authoring assistant."""

    model_config = ConfigDict(extra="forbid")

    message: str = Field(min_length=1, max_length=8_000)
    attachments: list[SkillAssistAttachmentPayload] = Field(default_factory=list, max_length=_MAX_ASSISTANT_ATTACHMENTS)
    history: list[SkillAssistHistoryMessagePayload] = Field(default_factory=list, max_length=20)
    model: SkillAssistModelPayload | None = None
    target_path: str | None = None

    @field_validator("target_path")
    @classmethod
    def _validate_target_path(cls, value: str | None) -> str | None:
        """Normalize the optional destination path before planning an edit."""
        return normalize_skill_file_path(value) if value is not None else None


class SkillAssistDraftOperationPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation: Literal["upsert_text", "mkdir", "delete"]
    path: str
    content: str | None = None
    mime_type: str | None = None

    @field_validator("path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        """Normalize supplied draft paths and reject invalid or disallowed locations."""
        return normalize_skill_file_path(value)

    @model_validator(mode="after")
    def _validate_operation(self) -> SkillAssistDraftOperationPayload:
        """Require the inputs for the selected operation before modifying any draft."""
        if not is_assistant_writable_path(self.path):
            raise ValueError("path is outside the assistant writable area")
        if self.operation == "upsert_text" and self.content is None:
            raise ValueError("content is required for upsert_text")
        if self.operation == "delete" and self.path == _SKILL_MD:
            raise ValueError("SKILL.md cannot be deleted by the assistant")
        return self


class SkillAssistActionPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reply: str = Field(default="", max_length=4_000)
    suggestions: list[str] = Field(default_factory=list, max_length=3)
    suggested_name: str | None = Field(default=None, max_length=128)
    suggested_display_name: str | None = Field(default=None, max_length=128)
    operations: list[SkillAssistDraftOperationPayload] = Field(default_factory=list, max_length=10)


@dataclass(frozen=True, slots=True)
class SkillAssistActionResult:
    plan: SkillAssistActionPlan


@dataclass(frozen=True, slots=True)
class Revision:
    """The exact committed state used to prepare an upload outside SQL."""

    updated_at: datetime
    latest_version_id: str | None


@dataclass(frozen=True, slots=True)
class Replacement:
    """Scope binary reuse and the final revision check to this draft."""

    name: str
    revision: Revision
    candidates: dict[tuple[str, int], tuple[str, ...]]


@dataclass(frozen=True, slots=True)
class PublishSource:
    """Snapshot the files and their identity before loading any binary."""

    revision: Revision
    draft: Draft
    name_manually_edited: bool


@dataclass(frozen=True, slots=True)
class UploadedVersion:
    """A saved ZIP is made visible only by a successful publication transaction."""

    revision: Revision
    identity: SkillIdentity
    name_manually_edited: bool
    manifest: SkillVersionManifest
    file_id: str
    digest: str
    size: int


@dataclass(frozen=True, slots=True)
class AssistantDraft:
    """Only draft text and authoring metadata are supplied to the model."""

    name: str
    display_name: str
    description: str
    name_manually_edited: bool
    latest_published_version_id: str | None
    id: str


class DraftNameConflictError(SkillManagementServiceError):
    """A concurrent rename prevented the pending draft edit from being committed."""

    def __init__(self, name: str | None) -> None:
        """Expose a bounded conflict response without returning a database exception."""
        label = f'Skill name "{name}"' if name else "Skill name"
        super().__init__(
            "skill_name_conflict",
            f"{label} already exists. Please choose a different name.",
            status_code=422,
            details={"name": name} if name else {},
        )


def is_name_confirmation_suggestion(suggestion: str) -> bool:
    """Identify redundant name review prompts in a candidate follow-up."""
    normalized = suggestion.strip().lower()
    if "kebab" in normalized or "display-name" in normalized or "display name" in normalized:
        return True
    return any(marker in normalized for marker in ("review", "confirm", "choose", "finalize")) and any(
        marker in normalized for marker in ("name", "名称", "名字", "命名")
    )


def assistant_error_message(exc: Exception, *, fallback: str) -> str:
    """Expose a bounded provider error without returning a traceback to the client."""
    description = getattr(exc, "description", None)
    message = description if isinstance(description, str) and description.strip() else str(exc)
    message = message.strip()
    if message.startswith("[models] "):
        message = message.removeprefix("[models] ").strip()
    return message[:500] if message else fallback


class SkillAuthoringEditor(Protocol):
    """Read detached text and commit one validated draft operation at a time for the Builder."""

    def apply_draft_file_operation(
        self, *, tenant_id: str, user_id: str, skill_id: str, payload: SkillDraftFileOperationPayload
    ) -> dict[str, Any]: ...
    def assistant_draft(self, *, tenant_id: str, skill_id: str) -> tuple[AssistantDraft, list[DraftFile]]: ...
