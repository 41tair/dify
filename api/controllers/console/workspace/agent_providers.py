from flask_restx import Resource
from pydantic import RootModel

from controllers.common.schema import register_response_schema_models
from controllers.console import console_ns
from controllers.console.wraps import (
    account_initialization_required,
    setup_required,
    with_current_tenant_id,
)
from extensions.ext_application_services import application_services
from fields.base import ResponseModel
from libs.helper import dump_response
from libs.login import login_required
from services.entities.agent_provider import PluginAgentProviderEntity


class AgentProviderResponse(PluginAgentProviderEntity, ResponseModel):
    pass


class AgentProviderListResponse(RootModel[list[AgentProviderResponse]]):
    pass


register_response_schema_models(console_ns, AgentProviderListResponse, AgentProviderResponse)


@console_ns.route("/workspaces/current/agent-providers")
class AgentProviderListApi(Resource):
    @console_ns.doc("list_agent_providers")
    @console_ns.doc(description="Get list of available agent providers")
    @console_ns.response(
        200,
        "Success",
        console_ns.models[AgentProviderListResponse.__name__],
    )
    @setup_required
    @login_required
    @account_initialization_required
    @with_current_tenant_id
    def get(self, current_tenant_id: str):
        providers = application_services().model_catalog.agents.fetch_agent_strategy_providers(current_tenant_id)
        return AgentProviderListResponse.model_validate(providers, from_attributes=True).model_dump(mode="json")


@console_ns.route("/workspaces/current/agent-provider/<path:provider_name>")
class AgentProviderApi(Resource):
    @console_ns.doc("get_agent_provider")
    @console_ns.doc(description="Get specific agent provider details")
    @console_ns.doc(params={"provider_name": "Agent provider name"})
    @console_ns.response(
        200,
        "Success",
        console_ns.models[AgentProviderResponse.__name__],
    )
    @setup_required
    @login_required
    @account_initialization_required
    @with_current_tenant_id
    def get(self, current_tenant_id: str, provider_name: str):
        provider = application_services().model_catalog.agents.get_agent_provider(current_tenant_id, provider_name)
        return dump_response(AgentProviderResponse, provider)
