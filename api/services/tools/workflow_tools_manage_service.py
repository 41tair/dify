"""Publish and inspect tenant-owned workflow tools through detached provider records."""

import logging
from collections.abc import Callable
from dataclasses import replace
from typing import Protocol

from runtime_contracts.tools.api import ToolApiEntity
from runtime_contracts.tools.labels import emoji_icon_adapter
from runtime_contracts.tools.providers import ToolProviderApiEntity
from services.tools.tool_labels_service import valid_tool_labels
from services.tools.workflow_contracts import (
    ExistingWorkflowTool,
    NewWorkflowTool,
    WorkflowProviderRecord,
    WorkflowToolDetail,
    WorkflowToolMissingError,
    WorkflowToolSettings,
)
from services.workflow.tool_credentials import WorkflowToolEndUserAuthError, first_end_user_tool_node

logger = logging.getLogger(__name__)


class WorkflowProviders(Protocol):
    def read(
        self, tenant_id: str, *, tool_id: str | None = None, app_id: str | None = None
    ) -> list[WorkflowProviderRecord]: ...
    def save(
        self,
        tenant_id: str,
        target: NewWorkflowTool | ExistingWorkflowTool,
        settings: WorkflowToolSettings,
        validate: Callable[[WorkflowProviderRecord], None],
    ) -> WorkflowProviderRecord: ...
    def delete(self, tenant_id: str, tool_id: str) -> bool: ...


class WorkflowRuntime(Protocol):
    def validate(self, provider: WorkflowProviderRecord) -> None: ...
    def tool(self, provider: WorkflowProviderRecord) -> ToolApiEntity: ...
    def summary(self, provider: WorkflowProviderRecord, *, include_tool: bool) -> ToolProviderApiEntity: ...


class WorkflowToolManageService:
    def __init__(self, providers: WorkflowProviders, runtime: WorkflowRuntime) -> None:
        """Use the same scoped persistence and runtime validation for all management surfaces."""
        self._providers = providers
        self._runtime = runtime

    def _validate(self, provider: WorkflowProviderRecord) -> None:
        """Reject personal credentials and invalid parameters before committing the selected publication."""
        if provider.pinned is None:
            raise ValueError(f"Workflow not found for app {provider.app_id}")
        if node_id := first_end_user_tool_node(provider.pinned.graph_dict):
            raise WorkflowToolEndUserAuthError(node_id)
        try:
            self._runtime.validate(provider)
        except Exception as exc:
            raise ValueError(str(exc)) from exc

    def save(
        self, tenant_id: str, target: NewWorkflowTool | ExistingWorkflowTool, settings: WorkflowToolSettings
    ) -> WorkflowProviderRecord:
        """Pin the current publication. An omitted label set leaves existing labels intact during migration."""
        if settings.labels is not None:
            settings = replace(settings, labels=valid_tool_labels(settings.labels))
        return self._providers.save(tenant_id, target, settings, self._validate)

    def publish(
        self, tenant_id: str, target: NewWorkflowTool | ExistingWorkflowTool, settings: WorkflowToolSettings
    ) -> WorkflowToolDetail:
        """OpenAPI replacements require an existing visible tool. Return the exact publication just saved."""
        if isinstance(target, ExistingWorkflowTool):
            self._require_available(tenant_id, target.tool_id)
        return self._detail(self.save(tenant_id, target, settings))

    def _require_available(self, tenant_id: str, tool_id: str) -> WorkflowProviderRecord:
        """Match catalog visibility for a single OpenAPI identifier, including stale or invalid providers."""
        records = self._providers.read(tenant_id, tool_id=tool_id)
        if not records:
            raise WorkflowToolMissingError("Tool not found")
        try:
            self._runtime.validate(records[0])
        except Exception as exc:
            raise WorkflowToolMissingError("Tool not found") from exc
        return records[0]

    def describe(
        self, tenant_id: str, *, tool_id: str | None = None, app_id: str | None = None, require_available: bool = False
    ) -> WorkflowToolDetail:
        """Prefer the tool ID over the app ID. Only OpenAPI hides missing pinned definitions as missing tools."""
        if require_available and tool_id:
            return self._detail(self._require_available(tenant_id, tool_id))
        if not (tool_id or app_id):
            raise ValueError("incorrect workflow_tool_id or workflow_app_id")
        records = self._providers.read(tenant_id, tool_id=tool_id or None, app_id=app_id)
        if not records:
            raise WorkflowToolMissingError("Tool not found")
        return self._detail(records[0])

    def _detail(self, record: WorkflowProviderRecord) -> WorkflowToolDetail:
        """Keep the pinned schema when the app publishes again and report its synchronization state."""
        if not record.app_exists:
            raise ValueError(f"App {record.app_id} not found")
        if record.current_version is None:
            raise ValueError("Workflow not found")
        tool = self._runtime.tool(record)
        return WorkflowToolDetail(
            name=record.name,
            label=record.label,
            workflow_tool_id=record.id,
            workflow_app_id=record.app_id,
            icon=emoji_icon_adapter.validate_json(record.icon),
            description=record.description,
            parameters=[p.model_dump(mode="json") for p in record.parameter_configurations],
            output_schema=tool.output_schema,
            tool=tool,
            synced=record.current_version == record.version,
            privacy_policy=record.privacy_policy,
        )

    def list_tools(self, tenant_id: str, tool_id: str) -> list[ToolApiEntity]:
        """Return the single pinned tool independent of the current app publication."""
        records = self._providers.read(tenant_id, tool_id=tool_id)
        if not records:
            raise WorkflowToolMissingError(f"Tool {tool_id} not found")
        return [self._runtime.tool(records[0])]

    def catalog_entries(self, tenant_id: str, *, include_tool: bool) -> list[ToolProviderApiEntity]:
        """Skip unresolvable providers. The dedicated workflow list also includes the app ID and tool."""
        result: list[ToolProviderApiEntity] = []
        for record in self._providers.read(tenant_id):
            try:
                result.append(self._runtime.summary(record, include_tool=include_tool))
            except Exception:
                logger.exception("Failed to load workflow tool provider %s", record.id)
        return result

    def delete(self, tenant_id: str, tool_id: str, *, require_available: bool) -> None:
        """Retain idempotent Console deletion and the OpenAPI missing-provider error."""
        if require_available:
            self._require_available(tenant_id, tool_id)
        if not self._providers.delete(tenant_id, tool_id) and require_available:
            raise WorkflowToolMissingError("Tool not found")
