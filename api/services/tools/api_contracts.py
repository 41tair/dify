"""Detached API tool definitions for workspace management and migration."""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, TypedDict

from enums.tool import ApiProviderSchemaType
from runtime_contracts.tools.labels import EmojiIconDict
from services.tools.api_bundle import ApiToolBundle


class ApiToolProviderNotFoundError(ValueError):
    error_code = "api_tool_provider_not_found"
    provider_name: str
    tenant_id: str

    def __init__(self, provider_name: str, tenant_id: str):
        self.provider_name = provider_name
        self.tenant_id = tenant_id
        super().__init__(f"api provider {provider_name} does not exist")


class ApiSchemaParseResult(TypedDict):
    schema_type: str
    parameters_schema: list[dict[str, Any]]
    credentials_schema: list[dict[str, Any]]
    warning: dict[str, str]


class ApiToolPreviewResult(TypedDict, total=False):
    result: str
    error: str


class RemoteSchemaResult(TypedDict):
    schema: str


class SimpleSuccessResult(TypedDict):
    result: Literal["success"]


class ApiToolProviderDetail(TypedDict):
    """A custom API tool provider for display or authorized migration.

    ``credentials`` are decrypted, and masked unless the caller asked otherwise.
    ``privacy_policy`` is ``None`` when the provider has none. ``tools`` holds the
    provider's parsed tool bundles.
    """

    schema_type: str
    schema: str
    tools: list[ApiToolBundle]
    icon: EmojiIconDict
    description: str
    credentials: Mapping[str, Any]
    privacy_policy: str | None
    custom_disclaimer: str
    labels: list[str]


@dataclass(frozen=True, slots=True, kw_only=True)
class ApiProviderRecord:
    """One workspace-owned provider. A missing author means its creator account is unavailable."""

    id: str
    tenant_id: str
    user_id: str
    name: str
    icon: str
    schema: str
    schema_type: ApiProviderSchemaType
    description: str
    tools_str: str
    credentials_str: str = field(repr=False)
    privacy_policy: str | None
    custom_disclaimer: str
    author: str | None
    labels: tuple[str, ...]

    @property
    def tools(self) -> list[ApiToolBundle]:
        """Validate stored operations on demand, preserving the original bundle order."""
        return [ApiToolBundle.model_validate(tool) for tool in json.loads(self.tools_str)]
