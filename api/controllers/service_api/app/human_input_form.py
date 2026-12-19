"""
Service API human input form endpoints.

This module exposes app-token authenticated APIs for fetching and submitting
paused human input forms in workflow/chatflow runs.
"""

import json
import logging
from typing import Annotated, NoReturn, assert_never

from flask import Response, request
from flask_restx import Resource
from pydantic import WithJsonSchema
from werkzeug.exceptions import BadRequest, NotFound

from controllers.common.human_input import HumanInputFormSubmitPayload
from controllers.common.human_input_reads import serialize_form_v1, submission_errors
from controllers.common.schema import register_response_schema_models, register_schema_models
from controllers.console.wraps import model_validate
from controllers.service_api import service_api_ns
from controllers.service_api.flask_admission import service_api_end_user_admission
from controllers.service_api.schema import expect_with_user
from controllers.service_api.wraps import (
    FetchUserArg,
    WhereisUserArg,
    service_api_resource_admission,
)
from core.workflow.nodes.human_input.entities import (
    FileInputConfig,
    FileListInputConfig,
    FormInputConfig,
    ParagraphInputConfig,
    SelectInputConfig,
)
from domain.human_input_v2.resolved_form import ResolvedForm
from extensions.ext_application_services import application_services
from factories.human_input_v2_form_presentation import build_service_api_form_presentation
from fields.base import ResponseModel
from fields.human_input_v2 import (
    HumanInputActionResponse,
    HumanInputFileListResponse,
    HumanInputFileResponse,
    HumanInputParagraphResponse,
    HumanInputResponse,
    HumanInputSelectResponse,
    HumanInputStringListSourceResponse,
    HumanInputStringSourceResponse,
)
from libs.external_api import error_responses
from libs.helper import extract_remote_ip, to_timestamp
from machinery.context import AppRequestContext, ServiceApiEndUserContext
from services.human_input_service import (
    FormExpiredError,
    FormSubmittedError,
    InvalidFormDataError,
)
from services.human_input_v2.form_contracts import FormDefinitionV1
from services.human_input_v2.form_errors import HumanInputFormError, HumanInputFormErrorCode

logger = logging.getLogger(__name__)


Int64 = Annotated[int, WithJsonSchema({"format": "int64", "type": "integer"})]


class HumanInputFormDefinitionResponse(ResponseModel):
    form_content: str
    inputs: list[HumanInputResponse]
    resolved_default_values: dict[str, str]
    user_actions: list[HumanInputActionResponse]
    expiration_time: Int64 | None = None


class HumanInputFormSubmitResponse(ResponseModel):
    pass


register_schema_models(service_api_ns, HumanInputFormSubmitPayload)
register_response_schema_models(
    service_api_ns,
    HumanInputFormDefinitionResponse,
    HumanInputFormSubmitResponse,
)


def _form_input_response(form_input: FormInputConfig) -> HumanInputResponse:
    """Project a trusted input into its response DTO, preserving every wire value."""
    match form_input:
        case ParagraphInputConfig():
            source = form_input.default
            return HumanInputParagraphResponse(
                output_variable_name=form_input.output_variable_name,
                type="paragraph",
                default=(
                    HumanInputStringSourceResponse(type=source.type, selector=list(source.selector), value=source.value)
                    if source is not None
                    else None
                ),
            )
        case SelectInputConfig():
            source = form_input.option_source
            return HumanInputSelectResponse(
                output_variable_name=form_input.output_variable_name,
                type="select",
                option_source=HumanInputStringListSourceResponse(
                    type=source.type, selector=list(source.selector), value=list(source.value)
                ),
            )
        case FileInputConfig():
            return HumanInputFileResponse(
                output_variable_name=form_input.output_variable_name,
                type="file",
                allowed_file_types=list(form_input.allowed_file_types),
                allowed_file_extensions=list(form_input.allowed_file_extensions),
                allowed_file_upload_methods=list(form_input.allowed_file_upload_methods),
            )
        case FileListInputConfig():
            return HumanInputFileListResponse(
                output_variable_name=form_input.output_variable_name,
                type="file-list",
                allowed_file_types=list(form_input.allowed_file_types),
                allowed_file_extensions=list(form_input.allowed_file_extensions),
                allowed_file_upload_methods=list(form_input.allowed_file_upload_methods),
                number_limits=form_input.number_limits,
            )
        case _:
            assert_never(form_input)


def _jsonify_v2_form_definition(resolved: ResolvedForm, expiration_time: int | None) -> Response:
    """Serialize an authorized form using explicitly constructed response DTOs."""
    presentation = build_service_api_form_presentation(resolved)
    response = HumanInputFormDefinitionResponse(
        form_content=presentation.form_content,
        inputs=[_form_input_response(form_input) for form_input in presentation.inputs],
        resolved_default_values=presentation.resolved_default_values,
        user_actions=[
            HumanInputActionResponse(id=action.id, title=action.title, button_style=action.button_style)
            for action in presentation.user_actions
        ],
        expiration_time=expiration_time,
    )
    return Response(response.model_dump_json(), mimetype="application/json")


def _raise_form_error(error: HumanInputFormError) -> NoReturn:
    # Keep the existing Service API errors instead of leaking Web App v2's
    # 409/410 statuses or its transport-specific error codes.
    match error.code:
        case HumanInputFormErrorCode.NOT_FOUND:
            raise NotFound("Form not found") from error
        case HumanInputFormErrorCode.ALREADY_SUBMITTED:
            assert error.form_id is not None
            raise FormSubmittedError(error.form_id) from error
        case HumanInputFormErrorCode.EXPIRED:
            assert error.form_id is not None
            raise FormExpiredError(error.form_id) from error
        case HumanInputFormErrorCode.INVALID_INPUT:
            description = str(error.__cause__) if error.__cause__ is not None else "Invalid form data"
            raise InvalidFormDataError(description) from error
        case HumanInputFormErrorCode.WORKFLOW_NOT_ACTIVE:
            raise BadRequest("The workflow is not paused with an active checkpoint.") from error


@service_api_ns.route("/form/human_input/<string:form_token>")
class WorkflowHumanInputFormApi(Resource):
    @error_responses(FormExpiredError, FormSubmittedError)
    @service_api_ns.doc(
        summary="Get Human Input Form",
        description=(
            "Retrieve a paused Human Input form's contents using the `form_token` from a "
            "`human_input_required` event. Requires **WebApp** delivery."
        ),
        tags=["Human Input"],
        responses={
            200: "Form contents retrieved successfully.",
            404: "`not_found` : Form not found.",
            412: (
                "- `human_input_form_submitted` : Form already submitted. Forms are one-shot; the first "
                "response wins regardless of which user submits it.\n"
                "- `human_input_form_expired` : The form's expiration time passed before submission arrived."
            ),
        },
    )
    @service_api_ns.doc("get_human_input_form")
    @service_api_ns.doc(description="Get a paused human input form by token")
    @service_api_ns.doc(params={"form_token": "Human input form token"})
    @service_api_ns.doc(
        responses={
            200: "Form retrieved successfully",
            401: "Unauthorized - invalid API token",
            404: "Form not found",
            412: "Form already submitted or expired",
        }
    )
    @service_api_ns.response(
        200,
        "Form retrieved successfully",
        service_api_ns.models[HumanInputFormDefinitionResponse.__name__],
    )
    @service_api_resource_admission
    def get(self, context: AppRequestContext, form_token: str):
        """Read only the admitted app's form and retain Service API status codes for both versions."""
        try:
            form = application_services().human_input_forms.service_api(
                context, form_token, extract_remote_ip(request) or None
            )
        except HumanInputFormError as error:
            _raise_form_error(error)
        if isinstance(form, FormDefinitionV1):
            return Response(json.dumps(serialize_form_v1(form), ensure_ascii=False), mimetype="application/json")
        return _jsonify_v2_form_definition(form.resolved_form, to_timestamp(form.expiration_time))

    @error_responses(FormExpiredError, FormSubmittedError, InvalidFormDataError)
    @service_api_ns.doc(
        summary="Submit Human Input Form",
        description=(
            "Submit the recipient's response to a paused Human Input form. The workflow resumes on "
            "acceptance; use [Stream Workflow Events](/api-reference/chatflows/stream-workflow-events) "
            "to follow subsequent events. Requires **WebApp** delivery."
        ),
        tags=["Human Input"],
        responses={
            200: "Form submitted successfully. The response body is an empty object.",
            400: (
                "- `bad_request` : Form recipient type is invalid.\n"
                "- `invalid_form_data` : Submission failed validation against the form definition."
            ),
            404: "`not_found` : Form not found.",
            412: (
                "- `human_input_form_submitted` : Form already submitted. Forms are one-shot; the first "
                "response wins regardless of which user submits it.\n"
                "- `human_input_form_expired` : The form's expiration time passed before submission arrived."
            ),
        },
    )
    @expect_with_user(service_api_ns, HumanInputFormSubmitPayload)
    @service_api_ns.doc("submit_human_input_form")
    @service_api_ns.doc(description="Submit a paused human input form by token")
    @service_api_ns.doc(params={"form_token": "Human input form token"})
    @service_api_ns.doc(
        responses={
            200: "Form submitted successfully",
            400: "Bad request - invalid submission data",
            401: "Unauthorized - invalid API token",
            404: "Form not found",
            412: "Form already submitted or expired",
        }
    )
    @service_api_ns.response(
        200,
        "Form submitted successfully",
        service_api_ns.models[HumanInputFormSubmitResponse.__name__],
    )
    @service_api_end_user_admission(
        fetch_user_arg=FetchUserArg(fetch_from=WhereisUserArg.JSON, required=True), document_app_errors=False
    )
    @model_validate(HumanInputFormSubmitPayload)
    def post(self, payload: HumanInputFormSubmitPayload, context: ServiceApiEndUserContext, form_token: str):
        try:
            with submission_errors():
                application_services().human_input_commands.service_api(
                    context, form_token, payload.action, payload.inputs
                )
        except HumanInputFormError as error:
            _raise_form_error(error)
        return {}, 200
