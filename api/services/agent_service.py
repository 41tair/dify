"""Agent provider adapters for runtime configuration and plugin metadata."""

import threading
from collections.abc import Mapping
from typing import cast

import contexts
from core.app.app_config.easy_ui_based_app.agent.manager import AgentConfigManager
from core.tools.entities.tool_entities import ToolProviderType
from core.tools.tool_manager import ToolManager
from models.model import AppModelConfigDict


class AgentService:
    @staticmethod
    def configured_tools(config: Mapping[str, object]) -> Mapping[str, tuple[str, str]]:
        """Initialize request-local provider caches and read the runtime's enabled tools in configuration order."""
        contexts.plugin_tool_providers.set({})
        contexts.plugin_tool_providers_lock.set(threading.Lock())
        agent = AgentConfigManager.convert(cast(AppModelConfigDict, config))
        if not agent:
            raise ValueError("Agent config not found")
        tools: dict[str, tuple[str, str]] = {}
        for tool in agent.tools or []:
            tools.setdefault(tool.tool_name, (tool.provider_type, tool.provider_id))
        return tools

    @staticmethod
    def icon(tenant_id: str, provider_type: str, provider_id: str) -> object:
        """Resolve a historical provider's icon with the same workspace scope and runtime error handling."""
        return ToolManager.get_tool_icon(
            tenant_id=tenant_id, provider_type=cast(ToolProviderType, provider_type), provider_id=provider_id
        )
