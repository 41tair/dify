"""Wire plugin callbacks to shared tenant, credential, file and model owners."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from sqlalchemy.orm import Session, sessionmaker

from adapters.files.signature import bind_plugin_file_uri, get_signed_file_uri_for_plugin
from adapters.plugin.app_invocation import AppScopedEndUserProvisioner, PluginAppInvocationService
from adapters.plugin.model_gateway import PluginModelGateway
from adapters.plugin.tool_invocation import PluginToolInvocationService
from adapters.webapp.parameters import app_parameter_limits
from services.data_source.provider_service import DatasourceProviderService
from services.file_request_service import FileRequestService
from services.inner_api.admission import InnerApiAdmission
from services.knowledge.retrieval.retrieval import KnowledgeRetriever
from services.plugin.datasource_backwards_invocation import PluginDatasourceBackwardsInvocation
from services.plugin.encryption_gateway import invoke_encrypt
from services.plugin.file_requests import PluginFileRequests
from services.plugin.invocation_contracts import RequestInvokeEncrypt
from services.plugin.model_invocation import PluginModelInvocationService
from services.plugin.node_invocation import PluginNodeInvocationService
from services.workflow_run_agg import WorkflowRunAgg
from services.workflow_service import WorkflowService


@dataclass(frozen=True, slots=True)
class PluginBridge:
    apps: PluginAppInvocationService
    nodes: PluginNodeInvocationService
    tools: PluginToolInvocationService
    models: PluginModelInvocationService
    datasources: PluginDatasourceBackwardsInvocation
    files: PluginFileRequests
    encrypt: Callable[[str, RequestInvokeEncrypt], Mapping[str, object]]


def build_plugin_bridge(
    *,
    database_client: sessionmaker[Session],
    admission: InnerApiAdmission,
    files: FileRequestService,
    end_users: AppScopedEndUserProvisioner,
    workflow: WorkflowService,
    knowledge_retrieval: KnowledgeRetriever,
    providers: DatasourceProviderService,
) -> PluginBridge:
    """Bind all callbacks to shared owners and execution dependencies without opening a session."""
    return PluginBridge(
        apps=PluginAppInvocationService(
            parameter_limits=app_parameter_limits,
            session_factory=database_client,
            execution_driver=WorkflowRunAgg.run,
            end_users=end_users,
            knowledge_retrieval=knowledge_retrieval,
        ),
        nodes=PluginNodeInvocationService(
            workflow=workflow,
            knowledge_retrieval=knowledge_retrieval,
        ),
        tools=PluginToolInvocationService(
            session_factory=database_client,
            execution_driver=WorkflowRunAgg.run,
            knowledge_retrieval=knowledge_retrieval,
        ),
        models=PluginModelInvocationService(PluginModelGateway(database_client)),
        datasources=PluginDatasourceBackwardsInvocation(providers=providers),
        files=PluginFileRequests(
            require_tenant=admission.require_tenant,
            sign_upload=get_signed_file_uri_for_plugin,
            downloads=files,
            bind_uri=bind_plugin_file_uri,
        ),
        encrypt=invoke_encrypt,
    )
