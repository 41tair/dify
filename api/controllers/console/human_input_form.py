"""
Console/Studio Human Input Form APIs.
"""

import json
from typing import Any

from flask import Response, jsonify
from flask_restx import Resource
from pydantic import RootModel

from controllers.common.errors import InvalidArgumentError, NotFoundError
from controllers.common.fields import EventStreamResponse
from controllers.common.human_input import HumanInputFormSubmitPayload
from controllers.common.human_input_reads import (
    FormExpiredError,
    FormSubmittedError,
    InvalidFormDataError,
    form_state_error,
    submission_errors,
)
from controllers.common.schema import register_response_schema_models, register_schema_models
from controllers.common.workflow_events import event_options, event_response
from controllers.console import console_ns
from controllers.console.flask_admission import console_account_admission, console_initialized_workspace
from controllers.console.wraps import model_validate
from extensions.ext_application_services import application_services
from libs.datetime_utils import to_utc_timestamp
from libs.external_api import error_responses
from machinery.context import RequestContext
from services.human_input_v2.form_contracts import ForeignConsoleFormError, FormDefinitionV1, FormSurfaceMismatchError
from services.human_input_v2.form_errors import FormStateError, HumanInputFormError
from services.workflow.events import RunUnavailableError, UnsupportedEventModeError


class ConsoleHumanInputFormDefinitionResponse(RootModel[dict[str, Any]]):
    root: dict[str, Any]


class ConsoleHumanInputFormSubmitResponse(RootModel[dict[str, Any]]):
    root: dict[str, Any]


register_schema_models(console_ns, HumanInputFormSubmitPayload)
register_response_schema_models(
    console_ns,
    ConsoleHumanInputFormDefinitionResponse,
    ConsoleHumanInputFormSubmitResponse,
    EventStreamResponse,
)


def _jsonify_form_definition(form: FormDefinitionV1) -> Response:
    """Serialize resolved v1 inputs and the historical integer expiration timestamp."""
    payload = {**form.payload, "expiration_time": to_utc_timestamp(form.expiration_time)}
    return Response(json.dumps(payload, ensure_ascii=False), mimetype="application/json")


@console_ns.route("/form/human_input/<string:form_token>")
class ConsoleHumanInputFormApi(Resource):
    """Console API for getting human input form definition."""

    @error_responses(FormSubmittedError)
    @console_account_admission()
    @console_ns.response(200, "Success", console_ns.models[ConsoleHumanInputFormDefinitionResponse.__name__])
    def get(self, context: RequestContext, form_token: str):
        """
        Get human input form definition by form token.

        GET /console/api/form/human_input/<form_token>
        """
        try:
            definition = application_services().human_input_forms.console(context.active_workspace_id, form_token)
        except ForeignConsoleFormError as error:
            raise NotFoundError("App not found") from error
        except FormStateError as error:
            raise form_state_error(error) from error
        except HumanInputFormError as error:
            raise NotFoundError(f"form not found, token={form_token}") from error
        return _jsonify_form_definition(definition)

    @error_responses(FormExpiredError, FormSubmittedError, InvalidFormDataError)
    @console_initialized_workspace
    @model_validate(HumanInputFormSubmitPayload)
    @console_ns.expect(console_ns.models[HumanInputFormSubmitPayload.__name__])
    @console_ns.response(200, "Success", console_ns.models[ConsoleHumanInputFormSubmitResponse.__name__])
    def post(
        self,
        payload: HumanInputFormSubmitPayload,
        context: RequestContext,
        form_token: str,
    ):
        """
        Submit human input form by form token.

        POST /console/api/form/human_input/<form_token>

        Request body:
        {
            "inputs": {
                "content": "User input content"
            },
            "action": "Approve"
        }
        """
        try:
            with submission_errors():
                application_services().human_input_commands.console(
                    context.active_workspace_id, context.account_id, form_token, payload.action, payload.inputs
                )
        except ForeignConsoleFormError as error:
            raise NotFoundError("App not found") from error
        except FormSurfaceMismatchError as error:
            raise NotFoundError("form not found") from error
        except HumanInputFormError as error:
            raise NotFoundError(f"form not found, token={form_token}") from error
        return jsonify({})


@console_ns.route("/workflow/<string:workflow_run_id>/events")
class ConsoleWorkflowEventsApi(Resource):
    """Console API for getting workflow execution events after resume."""

    @console_ns.response(200, "SSE event stream", console_ns.models[EventStreamResponse.__name__])
    @console_initialized_workspace
    def get(self, context: RequestContext, workflow_run_id: str):
        """
        Get workflow execution events stream after resume.

        GET /console/api/workflow/<workflow_run_id>/events

        Returns Server-Sent Events stream.
        """
        try:
            events = application_services().workflow_events.console(
                context, run_id=workflow_run_id, options=event_options()
            )
        except RunUnavailableError as error:
            raise NotFoundError(str(error)) from None
        except UnsupportedEventModeError:
            raise InvalidArgumentError(f"cannot subscribe to workflow run, workflow_run_id={workflow_run_id}") from None
        return event_response(events, keep_request_context=True)
