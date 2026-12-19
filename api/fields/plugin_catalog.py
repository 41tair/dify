"""Console plugin catalog schemas, including the daemon declarations used by Swagger."""

from collections.abc import Mapping
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from core.plugin.entities.plugin import PluginDeclaration, PluginEntity
from domain.plugins.catalog import PluginCategory
from enums.tool import ToolProviderType
from fields.base import ResponseModel
from runtime_contracts.i18n import I18nObject
from runtime_contracts.plugin.dependencies import PluginInstallationSource
from services.entities.model_provider_entities import ProviderEntityResponse
from services.plugin.catalog_contracts import LatestPluginCache


class ParserList(BaseModel):
    page: int = Field(default=1, ge=1, description="Page number")
    page_size: int = Field(default=256, ge=1, le=256, description="Page size (1-256)")


class PluginCategoryListQuery(BaseModel):
    page: int = Field(default=1, ge=1, description="Page number")
    page_size: int = Field(default=256, ge=1, le=256, description="Page size (1-256)")
    query: str = Field(default="", max_length=256, description="Case-insensitive search query")
    tags: list[str] = Field(default_factory=list, max_length=128, description="Match any plugin tag")
    language: Literal["en_US", "zh_Hans", "ja_JP", "pt_BR"] = Field(
        default="en_US", description="Language used for localized label and description search"
    )


class PluginInstalledIdsQuery(BaseModel):
    category: PluginCategory = Field(description="Plugin category to include")


class ParserLatest(BaseModel):
    plugin_ids: list[str]


class ParserIcon(BaseModel):
    tenant_id: str
    filename: str


class ParserAsset(BaseModel):
    plugin_unique_identifier: str
    file_name: str


class ParserPluginIdentifierQuery(BaseModel):
    plugin_unique_identifier: str


class PluginDeclarationResponse(ResponseModel):
    version: str
    author: str | None
    name: str
    description: I18nObject
    icon: str
    icon_dark: str | None = None
    label: I18nObject
    category: PluginCategory
    created_at: datetime
    resource: Mapping[str, Any]
    plugins: Mapping[str, list[str] | None]
    tags: list[str] = Field(default_factory=list)
    repo: str | None = None
    verified: bool = False
    tool: Mapping[str, Any] | None = None
    model: ProviderEntityResponse | None = None
    endpoint: Mapping[str, Any] | None = None
    agent_strategy: Mapping[str, Any] | None = None
    datasource: Mapping[str, Any] | None = None
    trigger: Mapping[str, Any] | None = None
    meta: Mapping[str, Any]


class ParserReadme(BaseModel):
    plugin_unique_identifier: str
    language: str = Field(default="en-US")


class PluginCategoryInstalledPluginResponse(ResponseModel):
    id: str
    name: str
    tenant_id: str
    plugin_id: str
    plugin_unique_identifier: str
    endpoints_active: int
    endpoints_setups: int
    installation_id: str
    declaration: PluginDeclarationResponse
    runtime_type: str
    version: str
    created_at: datetime
    updated_at: datetime
    source: PluginInstallationSource
    checksum: str
    meta: Mapping[str, Any]


class PluginCategoryBuiltinToolResponse(ResponseModel):
    model_config = ConfigDict(extra="allow")

    author: str
    name: str
    label: I18nObject
    description: I18nObject
    parameters: list[Mapping[str, Any]] | None = None
    labels: list[str]
    output_schema: Mapping[str, object]


class PluginCategoryBuiltinToolProviderResponse(ResponseModel):
    model_config = ConfigDict(extra="allow")

    id: str
    author: str
    name: str
    plugin_id: str | None
    plugin_unique_identifier: str | None
    description: I18nObject
    icon: str | Mapping[str, str]
    icon_dark: str | Mapping[str, str] | None
    label: I18nObject
    type: ToolProviderType
    team_credentials: Mapping[str, object]
    is_team_authorization: bool
    allow_delete: bool
    tools: list[PluginCategoryBuiltinToolResponse]
    labels: list[str]


class PluginCategoryListResponse(ResponseModel):
    plugins: list[PluginCategoryInstalledPluginResponse]
    builtin_tools: list[PluginCategoryBuiltinToolProviderResponse]
    has_more: bool


class PluginListResponse(ResponseModel):
    plugins: list[PluginEntity]
    total: int


class PluginInstalledIdsResponse(ResponseModel):
    plugin_ids: list[str]


class PluginVersionsResponse(ResponseModel):
    versions: Mapping[str, LatestPluginCache | None]


class PluginInstallationItemResponse(ResponseModel):
    id: str
    created_at: datetime
    updated_at: datetime
    tenant_id: str
    endpoints_setups: int
    endpoints_active: int
    runtime_type: str
    source: PluginInstallationSource
    meta: Mapping[str, Any]
    plugin_id: str
    plugin_unique_identifier: str
    version: str
    checksum: str
    declaration: PluginDeclarationResponse


class PluginInstallationsResponse(ResponseModel):
    plugins: list[PluginInstallationItemResponse]


class PluginManifestResponse(ResponseModel):
    manifest: PluginDeclaration


class PluginReadmeResponse(ResponseModel):
    readme: str
