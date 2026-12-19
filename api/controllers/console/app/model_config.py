"""Console model configuration publication."""

from flask_restx import Resource

from controllers.common.fields import SimpleResultResponse
from controllers.common.rbac import PlainApp, RBACCheck, RBACPermission
from controllers.common.schema import register_response_schema_models, register_schema_models
from controllers.console import console_ns
from controllers.console.app.admission import console_app_admission
from controllers.console.app.error import AppNotFoundError
from controllers.console.app.model_config_payload import AppModelConfigPayload
from controllers.console.flask_admission import console_account_admission
from controllers.console.wraps import account_initialization_required
from enums.account import TenantAccountRole
from extensions.ext_application_services import application_services
from machinery.context import AppRequestContext, RequestContext
from services.app.model_config_contracts import MODEL_CONFIG_MODES
from services.errors.app import ConsoleAppNotFoundError

register_schema_models(console_ns, AppModelConfigPayload)
register_response_schema_models(console_ns, SimpleResultResponse)


@console_ns.route("/apps/<uuid:app_id>/model-config")
class ModelConfigResource(Resource):
    @console_ns.doc("update_app_model_config")
    @console_ns.doc(description="Update application model configuration")
    @console_ns.doc(params={"app_id": "Application ID"})
    @console_ns.expect(console_ns.models[AppModelConfigPayload.__name__])
    @console_ns.response(
        200,
        "Model configuration updated successfully",
        console_ns.models[SimpleResultResponse.__name__],
    )
    @console_ns.response(400, "Invalid configuration")
    @console_ns.response(404, "App not found")
    # Publication checks edit and RBAC permissions before checking initialization.
    @console_account_admission(
        require_initialized=False,
        allowed_roles=frozenset({TenantAccountRole.OWNER, TenantAccountRole.ADMIN, TenantAccountRole.EDITOR}),
        rbac_checks=[RBACCheck(RBACPermission.APP_VIEW_LAYOUT, PlainApp())],
    )
    @account_initialization_required
    @console_app_admission(modes=MODEL_CONFIG_MODES)
    def post(self, context: RequestContext, app: AppRequestContext) -> dict[str, str]:
        """Pass only explicitly supplied fields to validation after App admission and report successful publication."""
        payload = AppModelConfigPayload.model_validate(console_ns.payload or {})
        try:
            application_services().apps.model_config.update(context, app, payload.model_dump(exclude_unset=True))
        except ConsoleAppNotFoundError as error:
            raise AppNotFoundError(str(error)) from error
        return {"result": "success"}
