"""Console Builder requests, HTTP error translation and SSE serialization.

Account and workspace admission precede feature checks. Operations with external
leases or a live subscription also require an idle request session first.
"""

import dataclasses
import functools
import logging
from collections.abc import Callable
from enum import StrEnum

from flask import Response, request
from flask_restx import Resource
from pydantic import ValidationError
from werkzeug.exceptions import BadRequest, Conflict, Forbidden, NotFound, ServiceUnavailable

from adapters.dify_builder import require_builder_feature, require_idle_request_session
from controllers.common.schema import (
    query_params_from_model,
    register_response_schema_models,
    register_schema_models,
    typed_event_stream_response,
)
from controllers.console.flask_admission import console_account_admission
from domain.dify_builder.errors import BadRequestError, BusyError, ConflictError, ModelUnavailableError, NotFoundError
from domain.dify_builder.models import Actor
from enums.account import TenantAccountRole
from extensions.application_services.dify_builder import build_service
from libs.helper import dump_response
from machinery.context import RequestContext
from runtime_contracts.builder.execution import BuilderExecutionPolicyError
from services.dify_builder import knowledge_spaces
from services.dify_builder.application.access import BuilderAccessDeniedError
from services.dify_builder.application.cognition_policy import CognitionPolicyDeniedError
from services.dify_builder.application.commands import ActionCommand, MessageCommand
from services.dify_builder.stream import (
    session_view_to_dict,
    stream_session_frames,
)

from . import console_ns
from .dify_builder_fields import (
    BuilderKnowledgePage,
    BuilderKnowledgeQuery,
    DifyBuilderClearConversationPayload,
    DifyBuilderCommandSubmissionResponse,
    DifyBuilderConversationLifecyclePayload,
    DifyBuilderConversationLifecycleResponse,
    DifyBuilderConversationListQuery,
    DifyBuilderConversationPageResponse,
    DifyBuilderCreatedSessionResponse,
    DifyBuilderCreateSessionPayload,
    DifyBuilderErrorResponse,
    DifyBuilderFixControlQuery,
    DifyBuilderFixControlResponse,
    DifyBuilderFixIntentPayload,
    DifyBuilderFixIntentResponse,
    DifyBuilderSessionViewResponse,
    DifyBuilderStreamEventResponse,
    DifyBuilderSubmitActionPayload,
    DifyBuilderSubmitMessagePayload,
    DifyBuilderTaskControlPayload,
)


class TaskControlOperation(StrEnum):
    STOP = "stop"
    RESUME = "resume"


class ConversationControlOperation(StrEnum):
    CLEAR = "clear"
    ABANDON = "abandon"


logger = logging.getLogger(__name__)


register_schema_models(
    console_ns,
    DifyBuilderCreateSessionPayload,
    DifyBuilderSubmitActionPayload,
    DifyBuilderSubmitMessagePayload,
    DifyBuilderTaskControlPayload,
    DifyBuilderConversationLifecyclePayload,
    DifyBuilderClearConversationPayload,
    DifyBuilderFixIntentPayload,
)
register_response_schema_models(
    console_ns,
    BuilderKnowledgePage,
    DifyBuilderCommandSubmissionResponse,
    DifyBuilderCreatedSessionResponse,
    DifyBuilderConversationPageResponse,
    DifyBuilderSessionViewResponse,
    DifyBuilderStreamEventResponse,
    DifyBuilderErrorResponse,
    DifyBuilderConversationLifecycleResponse,
    DifyBuilderFixControlResponse,
    DifyBuilderFixIntentResponse,
)


_EDIT_ROLES = frozenset(role for role in TenantAccountRole if TenantAccountRole.is_editing_role(role))


def dify_builder_required(func: Callable) -> Callable:
    @functools.wraps(func)
    def wrapper(self, context: RequestContext, *args, **kwargs):
        actor = Actor(account_id=context.account_id, tenant_id=context.active_workspace_id)
        try:
            require_builder_feature(actor)
        except CognitionPolicyDeniedError:
            return {"code": "feature_unavailable"}, 403
        return func(self, actor, *args, **kwargs)

    return wrapper


def without_request_read_transaction[**P, R](func: Callable[P, R]) -> Callable[P, R]:
    """Require that the authenticated wrappers left no request-scoped SQL before any real-call work."""

    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        require_idle_request_session()
        return func(*args, **kwargs)

    return wrapper


_SSE_HEADERS = {"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"}


def dify_builder_error_response(exc: Exception) -> tuple[dict, int] | None:
    if isinstance(exc, BuilderAccessDeniedError):
        raise Forbidden() from None
    if isinstance(exc, CognitionPolicyDeniedError):
        return {
            "code": "model_unavailable",
            "message": "Workspace Builder configuration requires administrator attention",
            "reason_code": exc.reason,
            "recoverable": True,
        }, 400
    if isinstance(exc, BuilderExecutionPolicyError):
        reason = exc.reason_code
        if reason in {"native_owner_mismatch", "execution_owner_mismatch"}:
            return {"code": "not_found"}, 404
        if reason == "execution_permission_denied":
            return {"code": "bad_request", "message": "Test permission denied", "reason_code": reason}, 403
        unavailable = reason in {
            "native_runtime_unavailable",
            "native_profile_unavailable",
            "native_binding_unavailable",
            "native_disclosure_unavailable",
        }
        return {
            "code": "feature_unavailable" if unavailable else "conflict",
            "message": "Test capability unavailable"
            if unavailable
            else "Test state changed; refresh before continuing",
            "reason_code": reason,
            "recoverable": True,
        }, 503 if unavailable else 409
    if isinstance(exc, ModelUnavailableError):
        return {"code": "model_unavailable", "message": "Builder model is unavailable", "recoverable": True}, 400
    if isinstance(exc, BadRequestError):
        return {"code": "bad_request"}, 400
    # NotFoundError ALWAYS maps to a generic 404 regardless of message text
    # (owner-mismatch must be indistinguishable from a missing session).
    if isinstance(exc, NotFoundError):
        return {"code": "not_found"}, 404
    if isinstance(exc, ConflictError):
        return {"code": "conflict"}, 409
    if isinstance(exc, BusyError):
        return {"code": "session_busy"}, 409
    return None


def _create(body, actor: Actor) -> dict | tuple[dict, int]:
    """Persist the opening context and return the session identity before dispatch."""
    try:
        payload = DifyBuilderCreateSessionPayload.model_validate(body).root
    except ValidationError:
        return {"code": "bad_request"}, 400

    try:
        view, requires_start = build_service().open_session(
            actor,
            **payload.model_dump(by_alias=True, exclude={"attachments"}),
            attachments=[str(item.upload_file_id) for item in payload.attachments],
        )
    except Exception as exc:
        mapped = dify_builder_error_response(exc)
        if mapped is None:
            raise
        return mapped
    return dump_response(
        DifyBuilderCreatedSessionResponse,
        {"session": session_view_to_dict(view), "requires_start": requires_start},
    )


def _command_response(
    session_id: str, actor: Actor, command: ActionCommand | MessageCommand
) -> dict | tuple[dict, int]:
    """Serialize the admission receipt or translate a rejected command."""
    try:
        receipt = build_service().submit_session_command(session_id, actor, command)
    except Exception as exc:
        mapped = dify_builder_error_response(exc)
        if mapped is None:
            raise
        return mapped
    return dump_response(
        DifyBuilderCommandSubmissionResponse,
        {
            "command_id": receipt.command_id,
            "pending": receipt.pending,
            "session": session_view_to_dict(receipt.session) if receipt.session is not None else None,
        },
    )


def _action(session_id: str, body, actor: Actor) -> dict | tuple[dict, int]:
    """Validate a user command and return its admission receipt."""
    try:
        payload = DifyBuilderSubmitActionPayload.model_validate(body)
    except ValidationError:
        return {"code": "bad_request"}, 400
    return _command_response(session_id, actor, ActionCommand(**payload.model_dump()))


def _message(session_id: str, body, actor: Actor) -> dict | tuple[dict, int]:
    """Validate a user turn and return its admission receipt."""
    try:
        payload = DifyBuilderSubmitMessagePayload.model_validate(body)
    except ValidationError:
        return {"code": "bad_request"}, 400
    return _command_response(
        session_id,
        actor,
        MessageCommand(
            payload.text,
            payload.base_version,
            payload.client_turn_id,
            [str(item.upload_file_id) for item in payload.attachments],
        ),
    )


def _task_control(session_id: str, body, actor: Actor, *, operation: TaskControlOperation) -> dict:
    """Parse a fixed task operation and serialize its authoritative JSON projection."""
    try:
        payload = DifyBuilderTaskControlPayload.model_validate(body)
    except ValidationError:
        raise BadRequest("Invalid task control request.") from None
    try:
        service = build_service()
        command = service.stop_task if operation == "stop" else service.resume_task
        view = command(
            session_id,
            actor,
            base_version=payload.base_version,
            client_action_id=payload.client_action_id,
            base_app_revision=payload.base_app_revision,
        )
    except BuilderAccessDeniedError:
        raise Forbidden() from None
    except NotFoundError:
        raise NotFound("Session not found.") from None
    except BadRequestError:
        raise BadRequest("Invalid task control request.") from None
    except (BusyError, ConflictError):
        raise Conflict("Task state conflict.") from None
    except BuilderExecutionPolicyError as error:
        if error.reason_code in {"native_owner_mismatch", "execution_owner_mismatch"}:
            raise NotFound("Session not found.") from None
        if error.reason_code == "execution_permission_denied":
            raise Forbidden() from None
        if error.reason_code in {
            "native_runtime_unavailable",
            "native_profile_unavailable",
            "native_binding_unavailable",
            "native_disclosure_unavailable",
        }:
            raise ServiceUnavailable("Task capability unavailable.") from None
        raise Conflict("Task state conflict.") from None
    return dump_response(DifyBuilderSessionViewResponse, session_view_to_dict(view))


def _conversation_control(session_id: str, body, actor: Actor, *, operation: ConversationControlOperation):
    """Confirmed lifecycle controls deliberately have no app-revision input."""
    payload_type = (
        DifyBuilderClearConversationPayload if operation == "clear" else DifyBuilderConversationLifecyclePayload
    )
    try:
        payload = payload_type.model_validate(body)
    except ValidationError:
        raise BadRequest("Invalid conversation control request.") from None
    try:
        service = build_service()
        command = service.clear_conversation if operation == "clear" else service.abandon_task
        receipt = command(session_id, actor, **payload.model_dump())
    except Exception as error:
        mapped = dify_builder_error_response(error)
        if mapped is None:
            raise
        return mapped
    return dump_response(DifyBuilderConversationLifecycleResponse, receipt)


def _fix_control_receipt(session_id: str, query, actor: Actor):
    try:
        payload = DifyBuilderFixControlQuery.model_validate(query)
    except ValidationError:
        raise BadRequest("Invalid Fix control receipt query.") from None
    try:
        receipt = build_service().read_fix_receipt(session_id, actor, **payload.model_dump())
    except Exception as error:
        mapped = dify_builder_error_response(error)
        if mapped is None:
            raise
        return mapped
    return dump_response(DifyBuilderFixControlResponse, receipt)


def _fix_intent(session_id: str, body, actor: Actor):
    try:
        payload = DifyBuilderFixIntentPayload.model_validate(body)
    except ValidationError:
        raise BadRequest("Invalid Fix intent request.") from None
    try:
        receipt = build_service().prepare_fix_intent(
            session_id,
            actor,
            base_version=payload.base_version,
            client_action_id=payload.client_action_id,
            failed_run_id=payload.failed_run_id,
            checklist_errors=[item.model_dump() for item in payload.checklist_errors] or None,
            model_config=dataclasses.asdict(payload.model_config_data) if payload.model_config_data else None,
        )
    except Exception as error:
        mapped = dify_builder_error_response(error)
        if mapped is None:
            raise
        return mapped
    return dump_response(
        DifyBuilderFixIntentResponse,
        {
            "fix_intent_id": receipt.fix_intent_id,
            "status": receipt.status,
            "session": session_view_to_dict(receipt.session),
        },
    )


def _get_session(session_id: str, actor: Actor) -> dict | tuple[dict, int]:
    try:
        view = build_service().get_session_view(session_id, actor)
    except Exception as exc:
        mapped = dify_builder_error_response(exc)
        if mapped is None:
            raise
        return mapped
    return dump_response(DifyBuilderSessionViewResponse, session_view_to_dict(view))


def _conversation(session_id: str, query_args, actor: Actor) -> dict | tuple[dict, int]:
    try:
        query = DifyBuilderConversationListQuery.model_validate(query_args)
    except ValidationError:
        return {"code": "bad_request"}, 400
    try:
        page = build_service().get_conversation_page(
            session_id,
            actor,
            limit=query.limit,
            before_seq=query.before_seq,
            after_seq=query.after_seq,
        )
    except Exception as exc:
        mapped = dify_builder_error_response(exc)
        if mapped is None:
            raise
        return mapped
    return dump_response(DifyBuilderConversationPageResponse, page)


def _stream(session_id: str, actor: Actor) -> Response | tuple[dict, int]:
    """Encode an authorized observation and transfer subscription cleanup to the response."""
    try:
        observation = build_service().observe_session(session_id, actor)
    except Exception as exc:
        mapped = dify_builder_error_response(exc)
        if mapped is None:
            raise
        return mapped
    try:
        return Response(
            stream_session_frames(
                session_view_to_dict(observation.view),
                observation.subscription,
                read_session_view=lambda: session_view_to_dict(observation.read_view()),
                initial_progress=observation.initial_progress,
                conversation_cleared=observation.conversation_cleared,
            ),
            mimetype="text/event-stream",
            headers=_SSE_HEADERS,
        )
    except BaseException:
        observation.subscription.close()
        raise


def _ping(body, actor: Actor) -> tuple[dict, int]:
    model_config = body.get("model_config") if isinstance(body, dict) else None
    try:
        from services.dify_builder.agent.ping import ping_model

        return ping_model(actor.tenant_id, model_config, account_id=actor.account_id), 200
    except Exception as exc:  # a health check returns ok:false rather than 500
        logger.warning("dify_builder agent ping failed: %s", exc)
        return {"ok": False, "error": str(exc)}, 200


@console_ns.route("/dify-builder/knowledge-bases")
class DifyBuilderKnowledgeBasesApi(Resource):
    @console_ns.doc(params=query_params_from_model(BuilderKnowledgeQuery))
    @console_ns.response(200, "Member-visible knowledge bases", console_ns.models[BuilderKnowledgePage.__name__])
    @console_account_admission(allowed_roles=_EDIT_ROLES)
    @dify_builder_required
    def get(self, actor: Actor):
        try:
            query = BuilderKnowledgeQuery.model_validate(request.args.to_dict(flat=True))
        except ValidationError as exc:
            raise BadRequest("Invalid knowledge catalogue query.") from exc
        choices, has_more = knowledge_spaces.search_choices(
            actor.tenant_id, actor.account_id, query.query, query.page, query.limit
        )
        return dump_response(
            BuilderKnowledgePage,
            {"data": [dataclasses.asdict(choice) for choice in choices], "has_more": has_more, "page": query.page},
        )


@console_ns.route("/dify-builder/sessions")
class DifyBuilderSessionsApi(Resource):
    @console_ns.expect(console_ns.models[DifyBuilderCreateSessionPayload.__name__])
    @console_ns.response(
        200,
        "Dify Builder session created",
        console_ns.models[DifyBuilderCreatedSessionResponse.__name__],
    )
    @console_ns.response(400, "Invalid request", console_ns.models[DifyBuilderErrorResponse.__name__])
    @console_account_admission(allowed_roles=_EDIT_ROLES)
    @dify_builder_required
    def post(self, actor: Actor):
        return _create(request.get_json(silent=True), actor)


@console_ns.route("/dify-builder/sessions/<string:session_id>")
class DifyBuilderSessionApi(Resource):
    @console_ns.response(
        200,
        "Dify Builder session state",
        console_ns.models[DifyBuilderSessionViewResponse.__name__],
    )
    @console_ns.response(404, "Session not found", console_ns.models[DifyBuilderErrorResponse.__name__])
    @console_account_admission(allowed_roles=_EDIT_ROLES)
    @dify_builder_required
    def get(self, actor: Actor, session_id: str):
        return _get_session(session_id, actor)


@console_ns.route("/dify-builder/sessions/<string:session_id>/conversation")
class DifyBuilderConversationApi(Resource):
    @console_ns.doc(params=query_params_from_model(DifyBuilderConversationListQuery))
    @console_ns.response(
        200,
        "Dify Builder conversation page",
        console_ns.models[DifyBuilderConversationPageResponse.__name__],
    )
    @console_ns.response(400, "Invalid request", console_ns.models[DifyBuilderErrorResponse.__name__])
    @console_ns.response(404, "Session not found", console_ns.models[DifyBuilderErrorResponse.__name__])
    @console_account_admission(allowed_roles=_EDIT_ROLES)
    @dify_builder_required
    def get(self, actor: Actor, session_id: str):
        return _conversation(
            session_id,
            request.args.to_dict(flat=True),
            actor,
        )


@console_ns.route("/dify-builder/sessions/<string:session_id>/stream")
class DifyBuilderSessionStreamApi(Resource):
    @typed_event_stream_response(console_ns, DifyBuilderStreamEventResponse)
    @console_ns.response(
        200,
        "Dify Builder session event stream",
        console_ns.models[DifyBuilderStreamEventResponse.__name__],
    )
    @console_ns.response(404, "Session not found", console_ns.models[DifyBuilderErrorResponse.__name__])
    @console_account_admission(allowed_roles=_EDIT_ROLES)
    @without_request_read_transaction
    @dify_builder_required
    def get(self, actor: Actor, session_id: str):
        return _stream(session_id, actor)


@console_ns.route("/dify-builder/sessions/<string:session_id>/actions")
class DifyBuilderActionsApi(Resource):
    @console_ns.expect(console_ns.models[DifyBuilderSubmitActionPayload.__name__])
    @console_ns.response(
        200,
        "Dify Builder action submitted",
        console_ns.models[DifyBuilderCommandSubmissionResponse.__name__],
    )
    @console_ns.response(400, "Invalid request", console_ns.models[DifyBuilderErrorResponse.__name__])
    @console_ns.response(404, "Session not found", console_ns.models[DifyBuilderErrorResponse.__name__])
    @console_ns.response(409, "Session conflict", console_ns.models[DifyBuilderErrorResponse.__name__])
    @console_account_admission(allowed_roles=_EDIT_ROLES)
    @dify_builder_required
    def post(self, actor: Actor, session_id: str):
        return _action(session_id, request.get_json(silent=True), actor)


@console_ns.route("/dify-builder/sessions/<string:session_id>/stop")
class DifyBuilderTaskStopApi(Resource):
    @console_ns.expect(console_ns.models[DifyBuilderTaskControlPayload.__name__])
    @console_ns.response(
        200,
        "Stopped task session state",
        console_ns.models[DifyBuilderSessionViewResponse.__name__],
    )
    @console_account_admission(allowed_roles=_EDIT_ROLES)
    @without_request_read_transaction
    @dify_builder_required
    def post(self, actor: Actor, session_id: str):
        return _task_control(
            session_id,
            request.get_json(silent=True),
            actor,
            operation=TaskControlOperation.STOP,
        )


@console_ns.route("/dify-builder/sessions/<string:session_id>/resume")
class DifyBuilderTaskResumeApi(Resource):
    @console_ns.expect(console_ns.models[DifyBuilderTaskControlPayload.__name__])
    @console_ns.response(
        200,
        "Resumed task session state",
        console_ns.models[DifyBuilderSessionViewResponse.__name__],
    )
    @console_account_admission(allowed_roles=_EDIT_ROLES)
    @without_request_read_transaction
    @dify_builder_required
    def post(self, actor: Actor, session_id: str):
        return _task_control(
            session_id,
            request.get_json(silent=True),
            actor,
            operation=TaskControlOperation.RESUME,
        )


@console_ns.route("/dify-builder/sessions/<string:session_id>/clear")
class DifyBuilderConversationClearApi(Resource):
    @console_ns.expect(console_ns.models[DifyBuilderClearConversationPayload.__name__])
    @console_ns.response(
        200, "Conversation cleared", console_ns.models[DifyBuilderConversationLifecycleResponse.__name__]
    )
    @console_account_admission(allowed_roles=_EDIT_ROLES)
    @without_request_read_transaction
    @dify_builder_required
    def post(self, actor: Actor, session_id: str):
        return _conversation_control(
            session_id,
            request.get_json(silent=True),
            actor,
            operation=ConversationControlOperation.CLEAR,
        )


@console_ns.route("/dify-builder/sessions/<string:session_id>/abandon")
class DifyBuilderTaskAbandonApi(Resource):
    @console_ns.expect(console_ns.models[DifyBuilderConversationLifecyclePayload.__name__])
    @console_ns.response(200, "Task abandoned", console_ns.models[DifyBuilderConversationLifecycleResponse.__name__])
    @console_account_admission(allowed_roles=_EDIT_ROLES)
    @without_request_read_transaction
    @dify_builder_required
    def post(self, actor: Actor, session_id: str):
        return _conversation_control(
            session_id,
            request.get_json(silent=True),
            actor,
            operation=ConversationControlOperation.ABANDON,
        )


@console_ns.route("/dify-builder/sessions/<string:session_id>/fix-intents")
class DifyBuilderFixIntentsApi(Resource):
    @console_ns.doc(params=query_params_from_model(DifyBuilderFixControlQuery))
    @console_ns.response(
        200, "Correlated durable Fix control receipt", console_ns.models[DifyBuilderFixControlResponse.__name__]
    )
    @console_ns.response(400, "Invalid receipt query", console_ns.models[DifyBuilderErrorResponse.__name__])
    @console_ns.response(404, "Owned receipt not found", console_ns.models[DifyBuilderErrorResponse.__name__])
    @console_ns.response(409, "Receipt task changed", console_ns.models[DifyBuilderErrorResponse.__name__])
    @console_account_admission(allowed_roles=_EDIT_ROLES)
    @dify_builder_required
    def get(self, actor: Actor, session_id: str):
        return _fix_control_receipt(session_id, request.args.to_dict(flat=True), actor)

    @console_ns.expect(console_ns.models[DifyBuilderFixIntentPayload.__name__])
    @console_ns.response(200, "Validated Fix intent", console_ns.models[DifyBuilderFixIntentResponse.__name__])
    @console_account_admission(allowed_roles=_EDIT_ROLES)
    @without_request_read_transaction
    @dify_builder_required
    def post(self, actor: Actor, session_id: str):
        return _fix_intent(session_id, request.get_json(silent=True), actor)


@console_ns.route("/dify-builder/sessions/<string:session_id>/messages")
class DifyBuilderMessagesApi(Resource):
    @console_ns.expect(console_ns.models[DifyBuilderSubmitMessagePayload.__name__])
    @console_ns.response(
        200,
        "Dify Builder message submitted",
        console_ns.models[DifyBuilderCommandSubmissionResponse.__name__],
    )
    @console_ns.response(400, "Invalid request", console_ns.models[DifyBuilderErrorResponse.__name__])
    @console_ns.response(404, "Session not found", console_ns.models[DifyBuilderErrorResponse.__name__])
    @console_ns.response(409, "Session conflict", console_ns.models[DifyBuilderErrorResponse.__name__])
    @console_account_admission(allowed_roles=_EDIT_ROLES)
    @dify_builder_required
    def post(self, actor: Actor, session_id: str):
        return _message(session_id, request.get_json(silent=True), actor)


@console_ns.route("/dify-builder/agent/ping")
class DifyBuilderAgentPingApi(Resource):
    @console_account_admission()
    @dify_builder_required
    def post(self, actor: Actor):
        return _ping(request.get_json(silent=True), actor)
