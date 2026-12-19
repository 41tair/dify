"""Agent strategy discovery in the plugin registry."""

from core.plugin.entities.plugin_daemon import (
    PluginDaemonRawResponse,
    as_plugin_daemon_json_array,
    as_plugin_daemon_json_object,
)
from core.plugin.impl.base import BasePluginClient
from core.plugin.impl.exc import PluginDaemonClientSideError
from models.provider_ids import GenericProviderID
from services.entities.agent_provider import PluginAgentProviderEntity


class AgentProviderClient(BasePluginClient):
    def fetch_agent_strategy_providers(self, tenant_id: str) -> list[PluginAgentProviderEntity]:
        """
        Fetch agent providers for the given tenant.
        """

        def transformer(json_response: PluginDaemonRawResponse) -> PluginDaemonRawResponse:
            """Precondition: validated envelope. Postcondition: enrich valid identities and return it."""
            for provider_value in as_plugin_daemon_json_array(json_response.data):
                provider = as_plugin_daemon_json_object(provider_value)
                declaration = as_plugin_daemon_json_object(provider.get("declaration"))
                provider_name = as_plugin_daemon_json_object(declaration.get("identity")).get("name")
                for strategy_value in as_plugin_daemon_json_array(declaration.get("strategies")):
                    strategy = as_plugin_daemon_json_object(strategy_value)
                    as_plugin_daemon_json_object(strategy.get("identity"))["provider"] = provider_name

            return json_response

        response = self._request_with_plugin_daemon_response(
            "GET",
            f"plugin/{tenant_id}/management/agent_strategies",
            list[PluginAgentProviderEntity],
            params={"page": 1, "page_size": 256},
            transformer=transformer,
        )

        for provider in response:
            provider.declaration.identity.name = f"{provider.plugin_id}/{provider.declaration.identity.name}"

            # override the provider name for each tool to plugin_id/provider_name
            for strategy in provider.declaration.strategies:
                strategy.identity.provider = provider.declaration.identity.name

        return response

    def fetch_agent_strategy_provider(self, tenant_id: str, provider: str) -> PluginAgentProviderEntity:
        """
        Fetch tool provider for the given tenant and plugin.
        """
        agent_provider_id = GenericProviderID(provider)

        def transformer(json_response: PluginDaemonRawResponse) -> PluginDaemonRawResponse:
            """Precondition: validated envelope. Postcondition: enrich valid identities and return it."""
            declaration = as_plugin_daemon_json_object(
                as_plugin_daemon_json_object(json_response.data).get("declaration")
            )
            for strategy_value in as_plugin_daemon_json_array(declaration.get("strategies")):
                strategy = as_plugin_daemon_json_object(strategy_value)
                as_plugin_daemon_json_object(strategy.get("identity"))["provider"] = agent_provider_id.provider_name

            return json_response

        response = self._request_with_plugin_daemon_response(
            "GET",
            f"plugin/{tenant_id}/management/agent_strategy",
            PluginAgentProviderEntity,
            params={"provider": agent_provider_id.provider_name, "plugin_id": agent_provider_id.plugin_id},
            transformer=transformer,
        )

        response.declaration.identity.name = f"{response.plugin_id}/{response.declaration.identity.name}"

        # override the provider name for each tool to plugin_id/provider_name
        for strategy in response.declaration.strategies:
            strategy.identity.provider = response.declaration.identity.name

        return response

    def get_agent_provider(self, tenant_id: str, provider_name: str) -> PluginAgentProviderEntity:
        """Translate daemon client errors for the console, preserving raw errors for runtime callers."""
        try:
            return self.fetch_agent_strategy_provider(tenant_id, provider_name)
        except PluginDaemonClientSideError as exc:
            raise ValueError(str(exc)) from exc
