"""Console full-draft credential preflight and test execution errors."""

from collections.abc import Callable
from functools import wraps

from flask_restx import Resource

from controllers.common.rbac import PlainApp, RBACCheck
from controllers.common.schema import register_response_schema_models
from controllers.console import console_ns
from controllers.console.flask_admission import console_account_admission
from domain.rbac.permissions import RBACPermission
from extensions.ext_application_services import application_services
from fields.base import ResponseModel
from libs.exception import BaseHTTPException
from libs.external_api import document_errors
from libs.helper import dump_response
from machinery.context import RequestContext
from services.workflow_test_credentials import (
    BUILDER_EDIT_ROLES,
    BuilderScope,
    TestCredentialNotReadyError,
    TestCredentialReadiness,
)


class TestCredentialsNotReadyError(BaseHTTPException):
    code = 400
    error_code = "test_credentials_not_ready"
    description = "Required test credentials are not ready."
    details_model = TestCredentialReadiness


def test_credential_errors[**P, R](view: Callable[P, R]) -> Callable[P, R]:
    @wraps(view)
    def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return view(*args, **kwargs)
        except TestCredentialNotReadyError as exc:
            error = TestCredentialsNotReadyError()
            assert error.data is not None
            error.data["details"] = exc.result.model_dump(mode="json")
            raise error from exc

    return document_errors(wrapped, TestCredentialsNotReadyError)


class TestCredentialPreflightResponse(TestCredentialReadiness, ResponseModel):
    pass


register_response_schema_models(console_ns, TestCredentialPreflightResponse)


@console_ns.route("/apps/<uuid:app_id>/workflows/draft/test-credentials/preflight")
class TestCredentialPreflightApi(Resource):
    @console_ns.doc(
        description="Check all EndUser test credentials in the current saved draft. "
        "No request body or draft hash is required. Returns readiness without creating a Run or executing tools; "
        "existing workspace OAuth credentials may be refreshed. Actual test execution checks credentials again."
    )
    @console_ns.response(
        200, "Full draft test credential readiness", console_ns.models[TestCredentialPreflightResponse.__name__]
    )
    @console_account_admission(
        allowed_roles=BUILDER_EDIT_ROLES,
        rbac_checks=[RBACCheck(RBACPermission.APP_TEST_AND_RUN, PlainApp())],
    )
    def post(self, context: RequestContext, app_id: str):
        """Check the admitted Builder's saved draft with no body, leaving execution and draft state untouched."""
        result = application_services().workflow_test_credentials.preflight(
            BuilderScope(context.active_workspace_id, str(app_id), context.account_id)
        )
        return dump_response(TestCredentialPreflightResponse, result)
