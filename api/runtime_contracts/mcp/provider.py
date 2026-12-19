"""MCP provider settings, OAuth outcomes and discovery results shared across adapters."""

from collections.abc import Mapping
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, Secret

from runtime_contracts.mcp.types import OAuthClientInformation, OAuthMetadata

UNCHANGED_SERVER_URL_PLACEHOLDER = "[__HIDDEN__]"


class IdentityMode(StrEnum):
    """How Dify forwards the end-user's identity to an MCP server."""

    OFF = "off"
    IDP_TOKEN = "idp_token"


class MCPAuthentication(BaseModel):
    client_id: str
    client_secret: str | None = None


class MCPConfiguration(BaseModel):
    timeout: float = 30
    sse_read_timeout: float = 300


class ReconnectResult(BaseModel):
    """Result of reconnecting to an MCP provider"""

    authed: bool = Field(description="Whether the provider is authenticated")
    tools: str = Field(description="JSON string of tool list")
    encrypted_credentials: str = Field(description="JSON string of encrypted credentials")


class ServerUrlValidationResult(BaseModel):
    """Result of server URL validation check"""

    needs_validation: bool
    validation_passed: bool = False
    reconnect_result: ReconnectResult | None = None
    encrypted_server_url: str | None = None
    server_url_hash: str | None = None

    @property
    def should_update_server_url(self) -> bool:
        """Check if server URL should be updated based on validation result"""
        return self.needs_validation and self.validation_passed and self.reconnect_result is not None


class ProviderUrlValidationData(BaseModel):
    """Data required for URL validation, extracted from database to perform network operations outside of session"""

    current_server_url_hash: str
    source_headers: str | None = Field(exclude=True, repr=False)
    headers: Secret[dict[str, str]] = Field(exclude=True, repr=False)
    timeout: float | None
    sse_read_timeout: float | None


class AuthActionType(StrEnum):
    """Types of actions that can be performed during auth flow."""

    SAVE_CLIENT_INFO = "save_client_info"
    SAVE_TOKENS = "save_tokens"
    SAVE_CODE_VERIFIER = "save_code_verifier"
    START_AUTHORIZATION = "start_authorization"
    SUCCESS = "success"


class AuthAction(BaseModel):
    """Represents an action that needs to be performed as a result of auth flow."""

    action_type: AuthActionType
    data: dict[str, Any]
    provider_id: str | None = None
    tenant_id: str | None = None


class AuthResult(BaseModel):
    """Result of auth function containing actions to be performed and response data."""

    actions: list[AuthAction]
    response: dict[str, str]


class OAuthCallbackState(BaseModel):
    """State data stored in Redis during OAuth callback flow."""

    provider_id: str
    tenant_id: str
    server_url: str
    metadata: OAuthMetadata | None = None
    client_information: OAuthClientInformation
    code_verifier: str
    redirect_uri: str


def schema_accepts_multiple_types(schema: Mapping[str, Any]) -> bool:
    """Whether a JSON schema property accepts more than one JSON type, e.g. `string` or `array`."""
    branches = [schema]
    for union_key in ("anyOf", "oneOf"):
        union_schemas = schema.get(union_key)
        if isinstance(union_schemas, list):
            branches.extend(branch for branch in union_schemas if isinstance(branch, Mapping))

    type_names: set[str] = set()
    for branch in branches:
        declared = branch.get("type")
        for type_name in declared if isinstance(declared, list) else [declared]:
            if isinstance(type_name, str) and type_name != "null":
                type_names.add("number" if type_name in ("integer", "float") else type_name)
    return len(type_names) > 1
