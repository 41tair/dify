from unittest.mock import patch

import pytest
from flask import Flask
from pydantic import ValidationError

from controllers.console.workspace.agent_providers import (
    AgentProviderApi,
    AgentProviderListApi,
    AgentProviderListResponse,
    AgentProviderResponse,
)
from controllers.console.workspace.error import AccountNotInitializedError
from core.agent.plugin_entities import AgentStrategyParameter
from core.plugin.impl.exc import PluginNotFoundError
from enums import DeploymentEdition
from enums.account import AccountStatus
from extensions.ext_application_services import ApplicationServices
from models.account import Account
from services.entities.agent_provider import PluginAgentProviderEntity
from tests.helpers.unit.config_override import apply_config_overrides
from tests.helpers.unit.model_factories import make_account, make_tenant


def _provider() -> PluginAgentProviderEntity:
    return PluginAgentProviderEntity.model_validate(
        {
            "provider": "agent",
            "plugin_id": "langgenius/agent",
            "plugin_unique_identifier": "langgenius/agent:0.0.2@checksum",
            "meta": {},
            "declaration": {
                "identity": {
                    "author": "langgenius",
                    "name": "langgenius/agent/agent",
                    "label": {"en_US": "Agent"},
                    "description": {"en_US": "Agent strategies"},
                    "icon": "icon.svg",
                },
                "strategies": [
                    {
                        "identity": {
                            "author": "langgenius",
                            "name": "reasoning",
                            "provider": "langgenius/agent/agent",
                            "label": {"en_US": "Reasoning"},
                        },
                        "description": {"en_US": "Reason with tools"},
                        "parameters": [
                            {"name": "tools", "type": "array[tools]", "label": {"en_US": "Tools"}},
                            {"name": "limit", "type": "number", "label": {"en_US": "Limit"}, "default": 0},
                            {"name": "enabled", "type": "boolean", "label": {"en_US": "Enabled"}, "default": False},
                        ],
                    }
                ],
            },
        }
    )


class TestAgentProviderListApi:
    def test_get_success(self, app: Flask) -> None:
        api = AgentProviderListApi()

        provider = _provider()

        with (
            app.test_request_context("/"),
            patch(
                "adapters.model_catalog.agents.AgentProviderClient.fetch_agent_strategy_providers",
                return_value=[provider],
            ) as list_providers,
        ):
            result = api.get()

        assert isinstance(result, list)
        assert result == [provider.model_dump(mode="json")]
        assert result[0]["declaration"]["identity"]["name"] == "langgenius/agent/agent"
        list_providers.assert_called_once_with("tenant1")

    def test_get_empty_list(self, app: Flask) -> None:
        api = AgentProviderListApi()

        with (
            app.test_request_context("/"),
            patch(
                "adapters.model_catalog.agents.AgentProviderClient.fetch_agent_strategy_providers",
                return_value=[],
            ),
        ):
            result = api.get()

        assert result == []


class TestAgentProviderApi:
    def test_get_success(self, app: Flask) -> None:
        api = AgentProviderApi()

        provider_name = "langgenius/agent/agent"
        provider = _provider()

        with (
            app.test_request_context("/"),
            patch(
                "adapters.model_catalog.agents.AgentProviderClient.get_agent_provider",
                return_value=provider,
            ) as get_provider,
        ):
            result = api.get(provider_name=provider_name)

        assert isinstance(result, dict)
        assert result == provider.model_dump(mode="json")
        assert result["meta"]["version"] is None
        strategy = result["declaration"]["strategies"][0]
        assert strategy["identity"]["provider"] == provider_name
        assert strategy["identity"]["icon"] is None
        assert strategy["features"] is None
        assert strategy["output_schema"] is None
        assert strategy["parameters"][0]["type"] == "array[tools]"
        assert strategy["parameters"][1]["default"] == 0
        assert strategy["parameters"][2]["default"] is False
        get_provider.assert_called_once_with("tenant1", provider_name)

    def test_get_provider_not_found(self, app: Flask) -> None:
        api = AgentProviderApi()

        provider_name = "langgenius/missing/agent"

        with (
            app.test_request_context("/"),
            patch(
                "adapters.model_catalog.agents.AgentProviderClient.fetch_agent_strategy_provider",
                side_effect=PluginNotFoundError("Agent provider is not installed"),
            ),
        ):
            with pytest.raises(ValueError, match="Agent provider is not installed"):
                api.get(provider_name=provider_name)


class TestAgentProviderResponseContract:
    def test_list_and_detail_share_the_plugin_declaration_schema(self) -> None:
        schema = AgentProviderListResponse.model_json_schema(mode="serialization")

        assert schema["type"] == "array"
        assert schema["items"] == {"$ref": "#/$defs/AgentProviderResponse"}
        declaration_schema = schema["$defs"]["AgentProviderResponse"]["properties"]["declaration"]
        assert declaration_schema == {"$ref": "#/$defs/AgentProviderEntityWithPlugin"}
        assert schema["$defs"]["AgentStrategyParameterType"]["enum"] == [
            value.value for value in AgentStrategyParameter.AgentStrategyParameterType
        ]

    def test_response_rejects_unsupported_single_tool_parameters(self) -> None:
        provider_data = _provider().model_dump(mode="json")
        provider_data["declaration"]["strategies"][0]["parameters"][0]["type"] = "tool-selector"

        with pytest.raises(ValidationError, match="array\\[tools\\]"):
            AgentProviderResponse.model_validate(provider_data)


@pytest.fixture(autouse=True)
def workspace_member(
    app: Flask, application_service_graph: ApplicationServices, monkeypatch: pytest.MonkeyPatch
) -> Account:
    """Keep the actual workspace gates and provide a signed-in account without browser credentials."""
    apply_config_overrides(
        monkeypatch, DEPLOYMENT_EDITION=DeploymentEdition.CLOUD, INIT_PASSWORD="", LOGIN_DISABLED=True
    )
    member = make_account(tenant=make_tenant(tenant_id="tenant1"))
    monkeypatch.setattr("libs.login.current_user", member)
    monkeypatch.setitem(app.extensions, "application_services", application_service_graph)
    return member


def test_provider_admission_precedes_plugin_access(app: Flask, workspace_member: Account) -> None:
    """Reject an uninitialized member before either catalogue request."""
    workspace_member.status = AccountStatus.UNINITIALIZED
    with app.test_request_context("/"), pytest.raises(AccountNotInitializedError):
        AgentProviderListApi().get()
    with app.test_request_context("/"), pytest.raises(AccountNotInitializedError):
        AgentProviderApi().get(provider_name="langgenius/agent/agent")
