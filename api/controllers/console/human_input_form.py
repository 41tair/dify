"""
Console/Studio Human Input Form APIs.
"""

import json
import logging
from collections.abc import Generator
from typing import Any

from flask import Response, jsonify, request, stream_with_context
from flask_restx import Resource
from pydantic import RootModel
from sqlalchemy import select
from sqlalchemy.orm import Session
from werkzeug.exceptions import Forbidden, NotFound

from controllers.common.errors import InvalidArgumentError, NotFoundError
from controllers.common.fields import EventStreamResponse
from controllers.common.human_input import HumanInputFormSubmitPayload
from controllers.common.human_input_reads import form_state_error, submission_errors
from controllers.common.rbac import PlainApp, RBACCheck, RBACPermission, enforce_rbac_checks
from controllers.common.schema import register_response_schema_models, register_schema_models
from controllers.console import console_ns
from controllers.console.flask_admission import console_account_admission
from controllers.console.wraps import (
    account_initialization_required,
    model_validate,
    with_current_tenant_id,
    with_current_user,
    with_current_user_id,
)
from core.app.apps.advanced_chat.app_generator import AdvancedChatAppGenerator
from core.app.apps.base_app_generator import BaseAppGenerator
from core.app.apps.common.workflow_response_converter import WorkflowResponseConverter
from core.app.apps.message_generator import MessageGenerator
from core.app.apps.workflow.app_generator import WorkflowAppGenerator
from core.db.session_factory import session_factory
from domain.human_input.recipients import HumanInputSurface
from enums.creator import CreatorUserRole
from extensions.ext_application_services import application_services
from libs.external_api import error_responses
from libs.login import login_required
from machinery.context import RequestContext
from models import Account, App
from models.model import AppMode
from models.workflow import WorkflowRun
from repositories.workflow.factory import WorkflowRepositoryFactory
from services.human_input_service import (
    FormExpiredError,
    FormSubmittedError,
    InvalidFormDataError,
)
from services.human_input_v2.form_contracts import ForeignConsoleFormError, FormDefinitionV1, FormSurfaceMismatchError
from services.human_input_v2.form_errors import FormStateError, HumanInputFormError
from services.workflow_event_snapshot_service import build_workflow_event_stream

logger = logging.getLogger(__name__)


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
    payload = {**form.payload, "expiration_time": int(form.expiration_time.timestamp())}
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
    @account_initialization_required
    @login_required
    @with_current_user_id
    @with_current_tenant_id
    @model_validate(HumanInputFormSubmitPayload)
    @console_ns.expect(console_ns.models[HumanInputFormSubmitPayload.__name__])
    @console_ns.response(200, "Success", console_ns.models[ConsoleHumanInputFormSubmitResponse.__name__])
    def post(
        self,
        payload: HumanInputFormSubmitPayload,
        current_tenant_id: str,
        account_id: str,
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
                    current_tenant_id, account_id, form_token, payload.action, payload.inputs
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
    @account_initialization_required
    @login_required
    @with_current_user
    @with_current_tenant_id
    def get(self, tenant_id: str, user: Account, workflow_run_id: str):
        """
        Get workflow execution events stream after resume.

        GET /console/api/workflow/<workflow_run_id>/events

        Returns Server-Sent Events stream.
        """
        session_maker = session_factory.get_session_maker()
        repo = WorkflowRepositoryFactory.create_api_workflow_run_repository(session_maker)
        workflow_run = repo.get_workflow_run_by_id_and_tenant_id(
            tenant_id=tenant_id,
            run_id=workflow_run_id,
        )
        if workflow_run is None:
            raise NotFoundError(f"WorkflowRun not found, id={workflow_run_id}")

        if workflow_run.created_by_role != CreatorUserRole.ACCOUNT:
            raise NotFoundError(f"WorkflowRun not created by account, id={workflow_run_id}")

        if workflow_run.created_by != user.id:
            raise NotFoundError(f"WorkflowRun not created by the current account, id={workflow_run_id}")

        with session_factory.create_session() as session:
            app = _retrieve_app_for_workflow_run(session, workflow_run)

        if workflow_run.finished_at is not None:
            # TODO(QuantumGhost): should we modify the handling for finished workflow run here?
            response = WorkflowResponseConverter.workflow_run_result_to_finish_response(
                task_id=workflow_run.id,
                workflow_run=workflow_run,
                creator_user=user,
            )

            payload = response.model_dump(mode="json")
            payload["event"] = response.event.value

            def _generate_finished_events() -> Generator[str]:
                yield f"data: {json.dumps(payload)}\n\n"

            event_generator = _generate_finished_events

        else:
            msg_generator = MessageGenerator()
            generator: type[BaseAppGenerator]
            match app.mode:
                case AppMode.ADVANCED_CHAT:
                    generator = AdvancedChatAppGenerator
                case AppMode.WORKFLOW:
                    generator = WorkflowAppGenerator
                case _:
                    raise InvalidArgumentError(f"cannot subscribe to workflow run, workflow_run_id={workflow_run.id}")

            include_state_snapshot = request.args.get("include_state_snapshot", "false").lower() == "true"
            continue_on_pause = request.args.get("continue_on_pause", "false").lower() == "true"
            include_node_details = False
            if include_state_snapshot:
                # Owning a run permits replay; internal details require the same admission as run history.
                try:
                    enforce_rbac_checks(
                        tenant_id=tenant_id,
                        account_id=user.id,
                        checks=[RBACCheck(RBACPermission.APP_CREATE_AND_MANAGEMENT, PlainApp())],
                        path_args={"app_id": app.id},
                    )
                except (Forbidden, NotFound):
                    pass
                else:
                    include_node_details = True

            def _generate_stream_events():
                if include_state_snapshot:
                    return generator.convert_to_event_stream(
                        build_workflow_event_stream(
                            app_mode=AppMode(app.mode),
                            workflow_run=workflow_run,
                            tenant_id=workflow_run.tenant_id,
                            app_id=workflow_run.app_id,
                            session_maker=session_maker,
                            human_input_surface=HumanInputSurface.CONSOLE,
                            include_node_details=include_node_details,
                            close_on_pause=not continue_on_pause,
                        )
                    )
                return generator.convert_to_event_stream(
                    msg_generator.retrieve_events(AppMode(app.mode), workflow_run.id),
                )

            event_generator = _generate_stream_events

        return Response(
            stream_with_context(event_generator()),  # pyrefly: ignore[no-matching-overload]
            mimetype="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
            },
        )


def _retrieve_app_for_workflow_run(session: Session, workflow_run: WorkflowRun) -> App:
    query = select(App).where(
        App.id == workflow_run.app_id,
        App.tenant_id == workflow_run.tenant_id,
    )
    app = session.scalars(query).first()
    if app is None:
        raise AssertionError(
            f"App not found for WorkflowRun, workflow_run_id={workflow_run.id}, "
            f"app_id={workflow_run.app_id}, tenant_id={workflow_run.tenant_id}"
        )

    return app
