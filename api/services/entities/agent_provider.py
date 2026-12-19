"""Public agent provider metadata returned by the plugin registry."""

from pydantic import BaseModel

from core.agent.plugin_entities import AgentProviderEntityWithPlugin
from core.plugin.entities.plugin import PluginDeclaration


class PluginAgentProviderEntity(BaseModel):
    provider: str
    plugin_unique_identifier: str
    plugin_id: str
    declaration: AgentProviderEntityWithPlugin
    meta: PluginDeclaration.Meta
