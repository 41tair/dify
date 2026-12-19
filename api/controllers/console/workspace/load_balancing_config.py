from flask_restx import Resource
from pydantic import BaseModel

from controllers.common.schema import register_response_schema_models, register_schema_models
from controllers.console import console_ns
from controllers.console.flask_admission import console_account_admission
from controllers.console.workspace.model_admission import privileged_balancing_role
from controllers.console.wraps import model_validate
from extensions.ext_application_services import application_services
from fields.base import ResponseModel
from graphon.model_runtime.entities.model_entities import ModelType
from graphon.model_runtime.errors.validate import CredentialsValidateFailedError
from machinery.context import RequestContext


class LoadBalancingCredentialPayload(BaseModel):
    model: str
    model_type: ModelType
    credentials: dict[str, str | bool]


class LoadBalancingCredentialValidateResponse(ResponseModel):
    result: str
    error: str | None = None


register_schema_models(console_ns, LoadBalancingCredentialPayload)
register_response_schema_models(console_ns, LoadBalancingCredentialValidateResponse)


@console_ns.route(
    "/workspaces/current/model-providers/<path:provider>/models/load-balancing-configs/credentials-validate"
)
class LoadBalancingCredentialsValidateApi(Resource):
    @console_ns.expect(console_ns.models[LoadBalancingCredentialPayload.__name__])
    @console_ns.response(
        200,
        "Credential validation result",
        console_ns.models[LoadBalancingCredentialValidateResponse.__name__],
    )
    @console_account_admission()
    @model_validate(LoadBalancingCredentialPayload)
    @privileged_balancing_role
    def post(
        self,
        req_data: LoadBalancingCredentialPayload,
        request_context: RequestContext,
        provider: str,
    ):
        return _validate_credentials(request_context, req_data, provider)


@console_ns.route(
    "/workspaces/current/model-providers/<path:provider>/models/load-balancing-configs/<string:config_id>/credentials-validate"
)
class LoadBalancingConfigCredentialsValidateApi(Resource):
    @console_ns.expect(console_ns.models[LoadBalancingCredentialPayload.__name__])
    @console_ns.response(
        200,
        "Credential validation result",
        console_ns.models[LoadBalancingCredentialValidateResponse.__name__],
    )
    @console_account_admission()
    @model_validate(LoadBalancingCredentialPayload)
    @privileged_balancing_role
    def post(
        self,
        req_data: LoadBalancingCredentialPayload,
        request_context: RequestContext,
        provider: str,
        config_id: str,
    ):
        return _validate_credentials(request_context, req_data, provider, config_id=config_id)


def _validate_credentials(
    ctx: RequestContext, payload: LoadBalancingCredentialPayload, provider: str, *, config_id: str | None = None
) -> dict[str, str]:
    """Validate a privileged caller's new or saved provider credentials and relay only the public result."""
    try:
        application_services().model_settings.balancing.validate_load_balancing_credentials(
            tenant_id=ctx.active_workspace_id,
            provider=provider,
            model=payload.model,
            model_type=payload.model_type,
            credentials=payload.credentials,
            config_id=config_id,
        )
    except CredentialsValidateFailedError as exc:
        return {"result": "error", "error": str(exc)}
    return {"result": "success"}
