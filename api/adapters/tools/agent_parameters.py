"""Build agent tool configuration for responses without changing stored config."""

import logging
from collections.abc import Mapping
from copy import deepcopy
from typing import cast

from pydantic import JsonValue, ValidationError

from adapters.tools import agent_runtime
from adapters.tools.parameters import ToolParameterConfigurationManager
from machinery.context import AppRequestContext
from runtime_contracts.agent_tool import AgentToolEntity

logger = logging.getLogger(__name__)


def agent_tool_parameters(
    app: AppRequestContext, actor_id: str, tool: AgentToolEntity
) -> ToolParameterConfigurationManager:
    """Bind the admitted App and account to runtime credential resolution and its App-specific cache."""
    runtime = agent_runtime.get_agent_tool_runtime(
        tenant_id=app.tenant_id, app_id=app.app_id, agent_tool=tool, user_id=actor_id
    )
    return ToolParameterConfigurationManager(
        tenant_id=app.tenant_id,
        tool_runtime=runtime,
        provider_name=tool.provider_id,
        provider_type=tool.provider_type,
        identity_id=f"AGENT.{app.app_id}",
    )


def mask_agent_tool_parameters(
    *, agent_mode: Mapping[str, JsonValue], app_id: str, tenant_id: str, user_id: str
) -> dict[str, JsonValue]:
    """Return a response copy, exposing parameters only after masking succeeds."""
    result = deepcopy(dict(agent_mode))
    app = AppRequestContext(tenant_id=tenant_id, app_id=app_id)
    for tool in cast(list[JsonValue], result.get("tools") or []):
        if isinstance(tool, dict):
            _mask_tool(app, user_id, tool)
    return result


def _mask_tool(app: AppRequestContext, user_id: str, tool: dict[str, JsonValue]) -> None:
    """Clear secrets in the response copy before attempting provider resolution, including malformed records."""
    unmasked_tool = dict(tool)
    if "tool_parameters" in tool:
        tool["tool_parameters"] = {}
    if len(unmasked_tool) <= 3:
        return
    try:
        agent_tool = AgentToolEntity.model_validate(unmasked_tool)
    except ValidationError:
        return
    try:
        manager = agent_tool_parameters(app, user_id, agent_tool)
        if agent_tool.tool_parameters:
            parameters = manager.decrypt_tool_parameters(agent_tool.tool_parameters)
            tool["tool_parameters"] = manager.mask_tool_parameters(parameters or {})
        else:
            tool["tool_parameters"] = {}
    except Exception:
        logger.exception("Failed to mask agent tool parameters for tool %s", agent_tool.tool_name)
