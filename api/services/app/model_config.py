"""Publish a Classic App configuration after provider validation and tenant-scoped secret restoration."""

import json
from collections.abc import Callable, Mapping
from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Protocol

from enums.app import AppMode
from machinery.context import AppRequestContext, RequestContext
from runtime_contracts.agent_tool import AgentToolEntity
from services.app.console_admission import require_app_mode
from services.app.model_config_contracts import MODEL_CONFIG_MODES, ModelConfigSource
from services.errors.app import ConsoleAppNotFoundError


class ModelConfigStore(Protocol):
    def model_config_source(self, app: AppRequestContext) -> ModelConfigSource:
        """Close the workspace-scoped read before validation. Reject inaccessible Apps."""
        ...

    def promote_agent_mode(self, app: AppRequestContext, source: ModelConfigSource) -> None:
        """Commit the existing compatibility upgrade separately before resolving tools."""
        ...

    def save_model_config(self, app: AppRequestContext, *, actor_id: str, config: Mapping[str, Any]) -> None:
        """Write the version, update the App and dispatch its signal in one transaction or roll back all three."""
        ...


class ModelConfigValidation(Protocol):
    def __call__(self, *, tenant_id: str, app_mode: AppMode, config: Mapping[str, Any]) -> Mapping[str, Any]:
        """Return validated settings with mode-specific defaults or raise the first validation error."""
        ...


class ToolParameters(Protocol):
    def decrypt_tool_parameters(self, parameters: dict[str, Any]) -> dict[str, Any]: ...
    def mask_tool_parameters(self, parameters: dict[str, Any]) -> dict[str, Any]: ...
    def encrypt_tool_parameters(self, parameters: dict[str, Any]) -> dict[str, Any]: ...
    def delete_tool_parameters_cache(self) -> None: ...


type ParameterLookup = Callable[[AppRequestContext, str, AgentToolEntity], ToolParameters]


@dataclass(frozen=True, slots=True)
class AppModelConfigService:
    store: ModelConfigStore
    validate: ModelConfigValidation
    parameters: ParameterLookup

    def update(self, context: RequestContext, app: AppRequestContext, payload: Mapping[str, Any]) -> None:
        """Publish an admitted App's parsed fields. Preserve omission, legacy promotion and signal ordering.

        Provider and tool I/O happen after releasing the source read and before the publication transaction.
        A failed signal rolls back the new version and pointer while retaining any earlier mode promotion.
        """
        if context.active_workspace_id != app.tenant_id:
            raise ConsoleAppNotFoundError("App not found.")
        source = self.store.model_config_source(app)
        require_app_mode(source.mode, MODEL_CONFIG_MODES)
        config = dict(self.validate(tenant_id=app.tenant_id, config=payload, app_mode=source.mode))
        previous = json.loads(source.agent_mode) if source.agent_mode else None
        if source.mode == AppMode.AGENT_CHAT and previous is None:
            raise ValueError("Original app model config not found")
        if previous is not None and (
            source.mode == AppMode.AGENT_CHAT
            or (previous.get("enabled") and previous.get("strategy") in {"function_call", "react"})
        ):
            if source.mode != AppMode.AGENT_CHAT:
                self.store.promote_agent_mode(app, source)
            agent = deepcopy(config.get("agent_mode")) or {
                "enabled": False,
                "strategy": None,
                "tools": [],
                "prompt": None,
            }
            self._prepare_tools(app, context.account_id, previous.get("tools") or [], agent.get("tools") or [])
            config["agent_mode"] = agent
        self.store.save_model_config(app, actor_id=context.account_id, config=config)

    def _prepare_tools(
        self, app: AppRequestContext, actor_id: str, previous: list[Any], submitted: list[dict[str, Any]]
    ) -> None:
        """Restore matching masked values in submitted tools and encrypt using the existing provider policy.

        New and existing tools use the same encryption policy. Unresolved providers can keep the empty
        parameter placeholders used by template Apps, but cannot safely classify populated fields.
        """
        prior: dict[tuple[str, str, str], tuple[ToolParameters, dict[str, Any], dict[str, Any]]] = {}
        for raw in previous:
            if isinstance(raw, dict) and len(raw) > 3:
                tool = AgentToolEntity.model_validate(raw)
                manager = self._resolve(app, actor_id, tool)
                if manager is not None:
                    clear = manager.decrypt_tool_parameters(tool.tool_parameters) if tool.tool_parameters else {}
                    masked = manager.mask_tool_parameters(clear or {}) if tool.tool_parameters else {}
                    prior[tool.provider_id, tool.provider_type, tool.tool_name] = manager, clear, masked

        for raw in submitted:
            tool = AgentToolEntity.model_validate(raw)
            original = prior.get((tool.provider_id, tool.provider_type, tool.tool_name))
            manager = original[0] if original else self._resolve(app, actor_id, tool)
            if manager is None and any(value is not None and value != "" for value in tool.tool_parameters.values()):
                raise ValueError("Cannot save tool parameters without a resolved provider")
            if manager is not None:
                manager.delete_tool_parameters_cache()
                if original and tool.tool_parameters:
                    _, clear, masked = original
                    for name, value in masked.items():
                        if name in tool.tool_parameters and tool.tool_parameters[name] == value:
                            tool.tool_parameters[name] = clear.get(name)
                if tool.tool_parameters:
                    raw["tool_parameters"] = manager.encrypt_tool_parameters(tool.tool_parameters)

    def _resolve(self, app: AppRequestContext, actor_id: str, tool: AgentToolEntity) -> ToolParameters | None:
        """Preserve unavailable provider entries unchanged. Never log submitted or decrypted parameter values."""
        try:
            return self.parameters(app, actor_id, tool)
        except Exception:
            return None
