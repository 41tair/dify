"""Plain built-in provider and credential values shared by HTTP and application services."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from pydantic import BaseModel, Field

from enums.credentials import CredentialType, PermissionEnum


class CredentialNotVisibleError(LookupError):
    """The admitted account cannot select this credential."""


class ApiKeyUnsupportedError(ValueError):
    """This provider or credential does not accept API keys."""


class CredentialWriteError(ValueError):
    """A provider rejected a credential write."""


@dataclass(frozen=True, slots=True)
class BuiltinProviderRecord:
    id: str
    tenant_id: str
    provider: str
    credential_type: str
    credentials: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class NewToolCredential:
    tenant_id: str
    user_id: str
    provider: str
    credential_type: CredentialType
    encrypted_credentials: str
    name: str | None
    expires_at: int
    visibility: PermissionEnum


@dataclass(frozen=True, slots=True)
class CredentialSummary:
    id: str
    name: str
    is_default: bool
    credential_type: CredentialType


class FormOption(Protocol):
    value: str


class CredentialField(Protocol):
    @property
    def name(self) -> str: ...
    @property
    def type(self) -> str: ...
    @property
    def required(self) -> bool: ...
    @property
    def label(self) -> BaseModel | None: ...
    @property
    def placeholder(self) -> BaseModel | None: ...
    @property
    def options(self) -> Sequence[FormOption] | None: ...


@dataclass(frozen=True, slots=True)
class ProviderCapabilities:
    label: BaseModel
    needs_credentials: bool
    credential_types: list[CredentialType]
    api_key_form: Sequence[CredentialField]


@dataclass(frozen=True, slots=True)
class ProviderDetails:
    capabilities: ProviderCapabilities
    configured: bool
    credentials: list[CredentialSummary]
    default: CredentialSummary | None


class ToolProviderCredentialApiEntity(BaseModel):
    id: str = Field(description="The unique id of the credential")
    name: str = Field(description="The name of the credential")
    provider: str = Field(description="The provider of the credential")
    credential_type: CredentialType = Field(description="The type of the credential")
    is_default: bool = Field(
        default=False, description="Whether the credential is the default credential for the provider in the workspace"
    )
    credentials: Mapping[str, object] = Field(description="The credentials of the provider", default_factory=dict)
    visibility: str = Field(
        default="all_team_members",
        description="Credential visibility: only_me, all_team_members, or partial_members",
    )
    created_by: str = Field(default="", description="User ID of the credential creator")
    partial_member_list: list[str] = Field(
        default_factory=list,
        description="List of user IDs allowed when visibility is partial_members",
    )
    from_other_member: bool = Field(
        default=False,
        description=(
            "True when this credential is being returned only because a workflow/agent node still "
            "references it but it would normally be hidden from this user by the visibility filter "
            "(another member's only_me credential). The frontend renders it as 'borrowed' — "
            "selectable until the node switches away, but not editable/deletable."
        ),
    )


class ToolProviderCredentialInfoApiEntity(BaseModel):
    supported_credential_types: list[CredentialType] = Field(
        description="The supported credential types of the provider"
    )
    is_oauth_custom_client_enabled: bool = Field(
        default=False, description="Whether the OAuth custom client is enabled for the provider"
    )
    credentials: list[ToolProviderCredentialApiEntity] = Field(description="The credentials of the provider")
