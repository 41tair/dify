from collections.abc import Generator
from contextlib import contextmanager
from uuid import UUID

from flask_restx import Resource

from controllers.common.rbac import PlainApp, RBACCheck
from controllers.common.schema import query_params_from_model
from controllers.console import console_ns
from controllers.console.app.error import (
    AppNotFoundError,
    InvalidTracingConfigError,
    TracingConfigAlreadyExistsError,
    TracingConfigConflictError,
    TracingConfigNotFoundError,
    TracingConfigProcessingError,
    TracingConfigVerificationFailedError,
    TracingProviderUnavailableError,
    UnsupportedTracingProviderError,
)
from controllers.console.app.tracing import (
    APP_TRACING_EDIT_ROLES,
    TraceAppConfigResponse,
    TraceConfigPayload,
    TraceProviderQuery,
    dump_trace_config,
    tracing_config_errors,
)
from controllers.console.flask_admission import console_account_admission
from controllers.console.wraps import (
    RBACPermission,
    model_validate,
)
from extensions.ext_application_services import application_services
from libs.external_api import error_responses
from libs.helper import dump_response
from machinery.context import RequestContext


@contextmanager
def _app_config_errors() -> Generator[None]:
    """Keep the App API's legacy fallback for malformed stored provider data."""
    try:
        with tracing_config_errors():
            yield
    except ValueError as error:
        raise TracingConfigProcessingError() from error


@console_ns.route("/apps/<uuid:app_id>/trace-config")
class TraceAppConfigApi(Resource):
    """
    Manage trace app configurations
    """

    @error_responses(
        AppNotFoundError, TracingConfigProcessingError, TracingProviderUnavailableError, UnsupportedTracingProviderError
    )
    @console_ns.doc("get_trace_app_config")
    @console_ns.doc(description="Get tracing configuration for an application")
    @console_ns.doc(params={"app_id": "Application ID"})
    @console_ns.doc(params=query_params_from_model(TraceProviderQuery))
    @console_ns.response(
        200,
        "Tracing configuration retrieved successfully",
        console_ns.models[TraceAppConfigResponse.__name__],
    )
    @console_ns.response(400, "Invalid request parameters or unsupported tracing provider")
    @console_ns.response(404, "Application not found")
    @console_ns.response(500, "Tracing configuration processing failed")
    @console_account_admission(
        rbac_checks=[RBACCheck(RBACPermission.APP_TRACING_CONFIG, PlainApp())],
    )
    @model_validate(TraceProviderQuery)
    def get(
        self,
        req_data: TraceProviderQuery,
        request_context: RequestContext,
        app_id: UUID,
    ):
        with _app_config_errors():
            trace_config = application_services().app_tracing_configs.get(
                context=request_context,
                app_id=str(app_id),
                tracing_provider=req_data.tracing_provider,
            )

        return dump_trace_config(trace_config)

    @error_responses(
        AppNotFoundError,
        InvalidTracingConfigError,
        TracingConfigAlreadyExistsError,
        TracingConfigProcessingError,
        TracingConfigVerificationFailedError,
        TracingProviderUnavailableError,
        UnsupportedTracingProviderError,
    )
    @console_ns.doc("create_trace_app_config")
    @console_ns.doc(description="Create a new tracing configuration for an application")
    @console_ns.doc(params={"app_id": "Application ID"})
    @console_ns.expect(console_ns.models[TraceConfigPayload.__name__])
    @console_ns.response(
        201,
        "Tracing configuration created successfully",
        console_ns.models[TraceAppConfigResponse.__name__],
    )
    @console_ns.response(400, "Invalid request parameters or tracing configuration")
    @console_ns.response(403, "Insufficient permissions")
    @console_ns.response(404, "Application not found")
    @console_ns.response(409, "Tracing configuration already exists")
    @console_ns.response(500, "Tracing configuration processing failed")
    @console_account_admission(
        allowed_roles=APP_TRACING_EDIT_ROLES,
        rbac_checks=[RBACCheck(RBACPermission.APP_TRACING_CONFIG, PlainApp())],
    )
    @model_validate(TraceConfigPayload)
    def post(
        self,
        req_data: TraceConfigPayload,
        request_context: RequestContext,
        app_id: UUID,
    ):
        """Create a new trace app configuration"""
        with _app_config_errors():
            application_services().app_tracing_configs.create(
                context=request_context,
                app_id=str(app_id),
                tracing_provider=req_data.tracing_provider,
                tracing_config=req_data.tracing_config,
                activate=req_data.activate,
            )

        return dump_response(TraceAppConfigResponse, {"result": "success"}, exclude_none=True), 201

    @error_responses(
        AppNotFoundError,
        InvalidTracingConfigError,
        TracingConfigNotFoundError,
        TracingConfigConflictError,
        TracingConfigProcessingError,
        TracingConfigVerificationFailedError,
        TracingProviderUnavailableError,
        UnsupportedTracingProviderError,
    )
    @console_ns.doc("update_trace_app_config")
    @console_ns.doc(description="Update an existing tracing configuration for an application")
    @console_ns.doc(params={"app_id": "Application ID"})
    @console_ns.expect(console_ns.models[TraceConfigPayload.__name__])
    @console_ns.response(
        200,
        "Tracing configuration updated successfully",
        console_ns.models[TraceAppConfigResponse.__name__],
    )
    @console_ns.response(400, "Invalid request parameters or tracing configuration")
    @console_ns.response(403, "Insufficient permissions")
    @console_ns.response(404, "Application or tracing configuration not found")
    @console_ns.response(500, "Tracing configuration processing failed")
    @console_account_admission(
        allowed_roles=APP_TRACING_EDIT_ROLES,
        rbac_checks=[RBACCheck(RBACPermission.APP_TRACING_CONFIG, PlainApp())],
    )
    @model_validate(TraceConfigPayload)
    def patch(
        self,
        req_data: TraceConfigPayload,
        request_context: RequestContext,
        app_id: UUID,
    ):
        """Update an existing trace app configuration"""
        with _app_config_errors():
            application_services().app_tracing_configs.update(
                context=request_context,
                app_id=str(app_id),
                tracing_provider=req_data.tracing_provider,
                tracing_config=req_data.tracing_config,
                activate=req_data.activate,
            )

        return dump_response(TraceAppConfigResponse, {"result": "success"}, exclude_none=True)

    @error_responses(
        AppNotFoundError, TracingConfigNotFoundError, TracingConfigProcessingError, UnsupportedTracingProviderError
    )
    @console_ns.doc("delete_trace_app_config")
    @console_ns.doc(description="Delete an existing tracing configuration for an application")
    @console_ns.doc(params={"app_id": "Application ID"})
    @console_ns.doc(params=query_params_from_model(TraceProviderQuery))
    @console_ns.response(204, "Tracing configuration deleted successfully")
    @console_ns.response(400, "Invalid request parameters or unsupported tracing provider")
    @console_ns.response(403, "Insufficient permissions")
    @console_ns.response(404, "Application or tracing configuration not found")
    @console_ns.response(500, "Tracing configuration processing failed")
    @console_account_admission(
        allowed_roles=APP_TRACING_EDIT_ROLES,
        rbac_checks=[RBACCheck(RBACPermission.APP_TRACING_CONFIG, PlainApp())],
    )
    @model_validate(TraceProviderQuery)
    def delete(
        self,
        req_data: TraceProviderQuery,
        request_context: RequestContext,
        app_id: UUID,
    ):
        """Delete an existing trace app configuration"""
        with _app_config_errors():
            application_services().app_tracing_configs.delete(
                context=request_context,
                app_id=str(app_id),
                tracing_provider=req_data.tracing_provider,
            )

        return "", 204
