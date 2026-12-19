"""Wire plugin callbacks to shared tenant, credential, file and model owners."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from sqlalchemy.orm import Session, sessionmaker

from services.data_source.provider_service import DatasourceProviderService
from services.file_request_service import FileRequestService
from services.inner_api_admission import InnerApiAdmission
from services.plugin.datasource_backwards_invocation import PluginDatasourceBackwardsInvocation
from services.plugin.encryption_gateway import invoke_encrypt
from services.plugin.file_requests import PluginFileRequests
from services.plugin.invocation_contracts import RequestInvokeEncrypt
from services.plugin.model_gateway import PluginModelGateway
from services.plugin.model_invocation import PluginModelInvocationService
from services.plugin.upload_signature import bind_plugin_file_uri, get_signed_file_uri_for_plugin


@dataclass(frozen=True, slots=True)
class PluginBridge:
    models: PluginModelInvocationService
    datasources: PluginDatasourceBackwardsInvocation
    files: PluginFileRequests
    encrypt: Callable[[str, RequestInvokeEncrypt], Mapping[str, object]]


def build_plugin_bridge(
    *,
    database_client: sessionmaker[Session],
    admission: InnerApiAdmission,
    files: FileRequestService,
    providers: DatasourceProviderService,
) -> PluginBridge:
    """Reuse composed owner lookups and inject only a session factory into the model runtime."""
    return PluginBridge(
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
