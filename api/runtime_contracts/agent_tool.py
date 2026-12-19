"""Validated Agent tool selection shared across Console and generation runtimes."""

from typing import Any

from pydantic import BaseModel, Field

from enums.tool import ToolProviderType


class AgentToolEntity(BaseModel):
    """
    Agent Tool Entity.
    """

    provider_type: ToolProviderType
    provider_id: str
    tool_name: str
    tool_parameters: dict[str, Any] = Field(default_factory=dict)
    plugin_unique_identifier: str | None = None
    credential_id: str | None = None
