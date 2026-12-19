"""Draft Human Input v2 message-template tests for the authenticated editor."""

from __future__ import annotations

from http import HTTPStatus

from flask_restx import Resource

from controllers.common.human_input_v2_contracts import (
    MessageTemplateTestRequest,
    MessageTemplateTestResponse,
)
from controllers.common.rbac import PlainApp, RBACCheck
from controllers.common.schema import register_response_schema_models, register_schema_models
from controllers.console import console_ns
from controllers.console.app.admission import console_app_admission
from controllers.console.flask_admission import console_account_admission
from domain.rbac.permissions import RBACPermission
from enums.app import AppMode
from extensions.ext_application_services import application_services
from libs.exception import BaseHTTPException
from libs.external_api import error_responses
from machinery.context import AppRequestContext, RequestContext
from services.human_input_v2.message_template_test_service import MessageTemplateSendError, MessageTemplateTestError
from services.workflow_test_credentials import BUILDER_EDIT_ROLES

_TEST = RBACCheck(RBACPermission.APP_TEST_AND_RUN, PlainApp())

register_schema_models(console_ns, MessageTemplateTestRequest)
register_response_schema_models(console_ns, MessageTemplateTestResponse)


class MessageTemplateTestHttpError(BaseHTTPException):
    code = HTTPStatus.BAD_REQUEST
    error_code = "message_template_test_invalid"


class MessageTemplateSendHttpError(BaseHTTPException):
    code = HTTPStatus.BAD_GATEWAY
    error_code = "message_template_test_send_failed"


def _send_test(context: RequestContext, app: AppRequestContext, node_id: str) -> dict[str, object]:
    """Send an admitted editor's draft template and translate validation and provider errors separately."""
    payload = MessageTemplateTestRequest.model_validate(console_ns.payload or {})
    try:
        service = application_services().human_input_templates(context)
        service.send_test(app_id=app.app_id, node_id=node_id, channel=payload.channel, inputs=payload.inputs)
    except MessageTemplateSendError as error:
        raise MessageTemplateSendHttpError(str(error)) from None
    except MessageTemplateTestError as error:
        raise MessageTemplateTestHttpError(str(error)) from None
    return MessageTemplateTestResponse().model_dump(mode="json")


@console_ns.route("/apps/<uuid:app_id>/workflows/draft/human-input/nodes/<string:node_id>/message-template/test")
class WorkflowDraftMessageTemplateTestApi(Resource):
    @error_responses(MessageTemplateTestHttpError, MessageTemplateSendHttpError)
    @console_ns.expect(console_ns.models[MessageTemplateTestRequest.__name__])
    @console_ns.response(200, "Success", console_ns.models[MessageTemplateTestResponse.__name__])
    @console_account_admission(rbac_checks=[_TEST])
    @console_app_admission(modes=(AppMode.WORKFLOW,), allowed_roles=BUILDER_EDIT_ROLES)
    def post(self, context: RequestContext, app: AppRequestContext, node_id: str):
        """Require run permission, visibility and editor access before parsing a message test."""
        return _send_test(context, app, node_id)


@console_ns.route(
    "/apps/<uuid:app_id>/advanced-chat/workflows/draft/human-input/nodes/<string:node_id>/message-template/test"
)
class AdvancedChatDraftMessageTemplateTestApi(Resource):
    @error_responses(MessageTemplateTestHttpError, MessageTemplateSendHttpError)
    @console_ns.expect(console_ns.models[MessageTemplateTestRequest.__name__])
    @console_ns.response(200, "Success", console_ns.models[MessageTemplateTestResponse.__name__])
    @console_account_admission(rbac_checks=[_TEST])
    @console_app_admission(modes=(AppMode.ADVANCED_CHAT,), allowed_roles=BUILDER_EDIT_ROLES)
    def post(self, context: RequestContext, app: AppRequestContext, node_id: str):
        """Require run permission, visibility and editor access before parsing a message test."""
        return _send_test(context, app, node_id)
