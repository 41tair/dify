from flask_restx import Resource
from pydantic import RootModel

from controllers.common.schema import register_response_schema_models
from controllers.console import console_ns
from controllers.console.flask_admission import console_account_admission
from extensions.ext_application_services import application_services
from fields.base import ResponseModel
from libs.helper import dump_response
from machinery.context import RequestContext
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
    @console_account_admission()
    def get(self, context: RequestContext):
        # List only the admitted workspace's providers and retain the published array schema.
        providers = application_services().model_catalog.agents.fetch_agent_strategy_providers(
            context.active_workspace_id
        )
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
    @console_account_admission()
    def get(self, context: RequestContext, provider_name: str):
        # Preserve the full provider path and propagate the existing missing-plugin error.
        provider = application_services().model_catalog.agents.get_agent_provider(
            context.active_workspace_id, provider_name
        )
        return dump_response(AgentProviderResponse, provider)
