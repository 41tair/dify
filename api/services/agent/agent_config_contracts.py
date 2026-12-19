"""Shared Agent configuration contracts for version selection and asset access."""

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class AgentConfigMutationSurface(StrEnum):
    AGENT_STUB = "agent_stub"
    CONSOLE = "console"


class AgentConfigVersionKind(StrEnum):
    SNAPSHOT = "snapshot"
    DRAFT = "draft"
    BUILD_DRAFT = "build_draft"

    def is_writable(self, surface: AgentConfigMutationSurface) -> bool:
        """The stub may edit private builds. Console editors may also edit shared drafts."""
        return self == AgentConfigVersionKind.BUILD_DRAFT or (
            surface == AgentConfigMutationSurface.CONSOLE and self == AgentConfigVersionKind.DRAFT
        )


class AgentConfigRuntimeMissingError(Exception):
    """The workspace has no runtime App for the requested Agent."""


class AgentConfigWorkflowMissingError(Exception):
    """No eligible Workflow or Chatflow is visible within the current tenant."""


class AgentConfigNodeUnboundError(Exception):
    """The selected Workflow draft node does not bind an Agent."""


class AgentConfigVersionMissingError(Exception):
    """The selected shared or account-owned configuration cannot be resolved."""


@dataclass(frozen=True, slots=True)
class AgentConfigSelection:
    tenant_id: str
    agent_id: str
    account_id: str | None
    version_id: str
    version_kind: AgentConfigVersionKind

    def require_account(self) -> str:
        """Require an owner for config operations that create or update assets."""
        if self.account_id is None:
            raise AgentConfigServiceError("missing_user_id", "user_id is required for config writes")
        return self.account_id


class ConfigFileRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["upload_file", "tool_file"]
    id: str


class AgentConfigServiceError(Exception):
    """Config operation failure mapped to HTTP status at controller boundaries."""

    code: str
    message: str
    status_code: int

    def __init__(self, code: str, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class ConfigPushFileItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    file_ref: ConfigFileRef | None = None


class ConfigPushSkillItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    file_ref: ConfigFileRef | None = None


class ConfigPushPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    files: list[ConfigPushFileItem] = Field(default_factory=list)
    skills: list[ConfigPushSkillItem] = Field(default_factory=list)
    env_text: str | None = None
    note: str | None = None


@dataclass(frozen=True, slots=True)
class ConfigDownload:
    filename: str
    mime_type: str
    payload: bytes


@dataclass(frozen=True, slots=True)
class ConfigDownloadRequest:
    """Short-lived data-plane metadata for one authorized Config asset."""

    filename: str
    mime_type: str
    size: int
    download_uri: str
