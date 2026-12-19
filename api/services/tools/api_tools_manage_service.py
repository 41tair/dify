"""Workspace API tools. Release persistence resources before parsing or invoking a provider."""

import json
from collections.abc import Callable
from dataclasses import replace
from typing import Any, Protocol
from uuid import uuid4

from core.tools.entities.api_entities import ToolApiEntity, ToolProviderApiEntity
from core.tools.entities.tool_entities import ApiProviderSchemaType
from core.tools.entities.values import default_tool_label_name_list
from services.tools.api_bundle import ApiToolBundle
from services.tools.api_contracts import (
    ApiProviderRecord,
    ApiSchemaParseResult,
    ApiToolPreviewResult,
    ApiToolProviderDetail,
    ApiToolProviderNotFoundError,
    RemoteSchemaResult,
    SimpleSuccessResult,
)


class ApiProviderMissingError(ValueError):
    """A lookup or deletion did not match a workspace provider."""


class ApiProviders(Protocol):
    def get(self, tenant_id: str, name: str) -> ApiProviderRecord | None: ...
    def list_providers(self, tenant_id: str) -> list[ApiProviderRecord]: ...
    def save(self, provider: ApiProviderRecord, *, original: ApiProviderRecord | None) -> None: ...
    def delete(self, tenant_id: str, name: str) -> bool: ...


class ApiRuntime(Protocol):
    def parser_api_schema(self, schema: str) -> ApiSchemaParseResult: ...
    def convert_schema_to_tool_bundles(
        self, schema: str, extra_info: dict[str, Any] | None = None
    ) -> tuple[list[ApiToolBundle], ApiProviderSchemaType]: ...
    def remote_schema(self, url: str) -> RemoteSchemaResult: ...
    def encrypt(
        self, provider: ApiProviderRecord, credentials: dict[str, Any], *, updating: bool
    ) -> tuple[str, Callable[[], None] | None]: ...
    def evict(self, tenant_id: str, name: str) -> None: ...
    def detail(self, provider: ApiProviderRecord, *, mask: bool) -> ApiToolProviderDetail: ...
    def tools(self, provider: ApiProviderRecord) -> list[ToolApiEntity]: ...
    def catalog_entry(self, provider: ApiProviderRecord) -> ToolProviderApiEntity | None: ...
    def summary(self, provider: ApiProviderRecord) -> ToolProviderApiEntity: ...
    def preview(
        self,
        tenant_id: str,
        provider: ApiProviderRecord,
        tool_bundles: list[ApiToolBundle],
        tool_name: str,
        credentials: dict[str, Any],
        parameters: dict[str, Any],
    ) -> ApiToolPreviewResult: ...


class ApiToolManageService:
    def __init__(self, providers: ApiProviders, runtime: ApiRuntime) -> None:
        """Use the same workspace repository for console, OpenAPI and migration operations."""
        self._providers = providers
        self._runtime = runtime

    def parser_api_schema(self, schema: str) -> ApiSchemaParseResult:
        """Validate the submitted schema and return its tools, credentials schema and warnings."""
        return self._runtime.parser_api_schema(schema)

    def get_api_tool_provider_remote_schema(self, user_id: str, tenant_id: str, url: str) -> RemoteSchemaResult:
        """Return only a remote document that passes the tool schema parser."""
        return self._runtime.remote_schema(url)

    def _require(self, tenant_id: str, name: str) -> ApiProviderRecord:
        """Return a detached provider or fail without disclosing other tenants' records."""
        provider = self._providers.get(tenant_id, name)
        if provider is None:
            raise ApiProviderMissingError(f"you have not added provider {name}")
        return provider

    def get_api_tool_provider(self, user_id: str, tenant_id: str, provider: str) -> ApiToolProviderDetail:
        """Always mask secret fields for workspace callers."""
        return self._runtime.detail(self._require(tenant_id, provider), mask=True)

    def list_api_tool_provider_tools(self, user_id: str, tenant_id: str, provider_name: str) -> list[ToolApiEntity]:
        """List operations and labels from the same workspace provider snapshot."""
        return self._runtime.tools(self._require(tenant_id, provider_name))

    def catalog_entries(self, tenant_id: str) -> list[ToolProviderApiEntity]:
        """List workspace metadata for the mixed catalogue without loading tools or decrypting credentials."""
        entries = []
        for provider in self._providers.list_providers(tenant_id):
            entry = self._runtime.catalog_entry(provider)
            if entry is not None:
                entries.append(entry)
        return entries

    def list_api_tools(self, tenant_id: str) -> list[ToolProviderApiEntity]:
        """Render providers only after the workspace query has finished."""
        return [self._runtime.summary(provider) for provider in self._providers.list_providers(tenant_id)]

    def delete_api_tool_provider(self, user_id: str, tenant_id: str, provider_name: str) -> SimpleSuccessResult:
        """Delete the scoped provider before evicting its name from the cache, or report it missing."""
        if not self._providers.delete(tenant_id, provider_name):
            raise ApiProviderMissingError(f"you have not added provider {provider_name}")
        self._runtime.evict(tenant_id, provider_name)
        return {"result": "success"}

    def create_api_tool_provider(
        self,
        user_id: str,
        tenant_id: str,
        provider_name: str,
        icon: dict[str, Any],
        credentials: dict[str, Any],
        schema_type: ApiProviderSchemaType,
        schema: str,
        privacy_policy: str,
        custom_disclaimer: str,
        labels: list[str],
    ) -> SimpleSuccessResult:
        """Create one workspace provider using the schema type detected from the document."""
        name = provider_name.strip()
        if self._providers.get(tenant_id, name) is not None:
            raise ValueError(f"provider {name} already exists")
        return self._save(
            user_id,
            tenant_id,
            name,
            icon,
            credentials,
            schema,
            privacy_policy,
            custom_disclaimer,
            labels,
            existing=None,
        )

    def update_api_tool_provider(
        self,
        user_id: str,
        tenant_id: str,
        provider_name: str,
        original_provider: str,
        icon: dict[str, Any],
        credentials: dict[str, Any],
        _schema_type: ApiProviderSchemaType,
        schema: str,
        privacy_policy: str | None,
        custom_disclaimer: str,
        labels: list[str],
    ) -> SimpleSuccessResult:
        """Replace a workspace provider, preserving its identity and echoed masked secrets."""
        existing = self._providers.get(tenant_id, original_provider)
        if existing is None:
            raise ApiToolProviderNotFoundError(original_provider, tenant_id)
        return self._save(
            user_id,
            tenant_id,
            provider_name.strip(),
            icon,
            credentials,
            schema,
            privacy_policy,
            custom_disclaimer,
            labels,
            existing=existing,
        )

    def _save(
        self,
        user_id: str,
        tenant_id: str,
        name: str,
        icon: dict[str, Any],
        credentials: dict[str, Any],
        schema: str,
        privacy_policy: str | None,
        custom_disclaimer: str,
        labels: list[str],
        *,
        existing: ApiProviderRecord | None,
    ) -> SimpleSuccessResult:
        """Parse and encrypt before the atomic write. Invalidate credentials only after commit."""
        extra_info: dict[str, Any] = {}
        bundles, detected = self._runtime.convert_schema_to_tool_bundles(schema, extra_info)
        if existing is None and len(bundles) > 100:
            raise ValueError("the number of apis should be less than 100")
        record = ApiProviderRecord(
            id=existing.id if existing else str(uuid4()),
            tenant_id=tenant_id,
            user_id=existing.user_id if existing else user_id,
            name=name,
            icon=json.dumps(icon),
            schema=schema,
            description=extra_info.get("description", ""),
            schema_type=detected,
            tools_str=json.dumps([tool.model_dump(mode="json") for tool in bundles]),
            credentials_str=existing.credentials_str if existing else "{}",
            privacy_policy=privacy_policy,
            custom_disclaimer=custom_disclaimer,
            author=existing.author if existing else None,
            labels=tuple(dict.fromkeys(label for label in labels if label in default_tool_label_name_list)),
        )
        encrypted, invalidate = self._runtime.encrypt(record, credentials, updating=existing is not None)
        self._providers.save(replace(record, credentials_str=encrypted), original=existing)
        if invalidate is not None:
            invalidate()
        if existing is not None and existing.name != name:
            self._runtime.evict(tenant_id, existing.name)
        return {"result": "success"}

    def test_api_tool_preview(
        self,
        tenant_id: str,
        provider_name: str,
        tool_name: str,
        credentials: dict[str, Any],
        parameters: dict[str, Any],
        schema_type: ApiProviderSchemaType | str,
        schema: str,
    ) -> ApiToolPreviewResult:
        """Run a declared operation with supplied parameters without storing a preview provider."""
        if schema_type not in [member.value for member in ApiProviderSchemaType]:
            raise ValueError(f"invalid schema type {schema_type}")
        try:
            bundles, _ = self._runtime.convert_schema_to_tool_bundles(schema)
        except ValueError as error:
            raise ValueError("invalid schema") from error
        if not any(bundle.operation_id == tool_name for bundle in bundles):
            raise ValueError(f"invalid tool name {tool_name}")
        provider = self._providers.get(tenant_id, provider_name)
        if provider is None:
            provider = ApiProviderRecord(
                id="",
                tenant_id=tenant_id,
                user_id="",
                name="",
                icon="",
                schema=schema,
                description="",
                schema_type=ApiProviderSchemaType.OPENAPI,
                tools_str=json.dumps([tool.model_dump(mode="json") for tool in bundles]),
                credentials_str="{}",
                privacy_policy=None,
                custom_disclaimer="",
                author=None,
                labels=(),
            )
        return self._runtime.preview(tenant_id, provider, bundles, tool_name, dict(credentials), parameters)
