"""Run routes on /openapi/v1: one per app mode."""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection, Generator, Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Final

from flask_restx import Resource
from werkzeug.exceptions import (
    BadRequest,
    Forbidden,
    HTTPException,
    InternalServerError,
    NotFound,
    TooManyRequests,
    Unauthorized,
)

import services
from constants.oauth_bearer import Scope
from constants.personal_access_token import PersonalAccessTokenPolicy
from controllers.common.fields import EventStreamResponse
from controllers.common.rbac import RBACPermission
from controllers.openapi import openapi_ns
from controllers.openapi._contract import Effect, Example, Kind, endpoint
from controllers.openapi._errors import (
    AppModeMismatch,
    AppNotPublished,
    RunNotFound,
    RunNotStoppable,
    TestCredentialsNotReady,
    require_uuid,
)
from controllers.openapi._files import materialize, merge_files
from controllers.openapi._hints import attach_stream_hints
from controllers.openapi._models import (
    AdvancedChatRunPayload,
    ChatRunPayload,
    CompletionRunPayload,
    DraftWorkflowRunPayload,
    Hint,
    RunPayloadBase,
    TaskStopResponse,
    WorkflowRunPayload,
)
from controllers.openapi.auth.admission import AppCallerContext
from controllers.openapi.auth.requirements import (
    EDITOR_ROLES,
    CheckAppAccess,
    CheckAppApiEnabled,
    CheckScope,
    CheckSubject,
    CheckWorkspaceMember,
    Requirement,
    account_app_guards,
)
from controllers.openapi.auth.subjects import AccountSubject, ExternalSsoSubject, ResourceAccessSubject
from controllers.openapi.human_input_form import with_form_hints
from controllers.service_api.app.error import (
    AppUnavailableError,
    CompletionRequestError,
    ConversationCompletedError,
    ProviderModelCurrentlyNotSupportError,
    ProviderNotInitializeError,
    ProviderQuotaExceededError,
    TriggerWorkflowServiceModeUnavailableError,
)
from controllers.web.error import InvokeRateLimitError as InvokeRateLimitHttpError
from domain.model_runtime.errors import (
    AppInvokeQuotaExceededError,
    ModelCurrentlyNotSupportError,
    ProviderTokenNotInitError,
    QuotaExceededError,
)
from enums.app import GRAPH_MODES, MESSAGE_MODES, AppMode, WorkflowStopOutcome
from extensions.ext_application_services import application_services
from graphon.model_runtime.errors.invoke import InvokeError
from runtime_contracts.generation import InvokeFrom
from services.errors.app import (
    IsDraftWorkflowError,
    WorkflowIdFormatError,
    WorkflowNotFoundError,
    WorkflowNotPublishedError,
)
from services.errors.app import (
    TriggerWorkflowServiceModeUnavailableError as TriggerWorkflowServiceModeUnavailableServiceError,
)
from services.errors.llm import InvokeRateLimitError
from services.run_job import JobOwner, RunPlan
from services.run_job.frames import MESSAGE_END_EVENT, reply_conversation_id
from services.run_job.generation import RunAppUnavailableError, RunCallerMissingError
from services.workflow_test_credentials import TestCredentialNotReadyError

logger = logging.getLogger(__name__)

# The service raises ValueError for a body the generator cannot run; its message names
# internals (variable ids, config keys), so the caller gets a fixed text and the log the detail.
_INVALID_RUN_INPUT: Final = "invalid run input"


@contextmanager
def _translate_service_errors(*, resource_access: bool = False) -> Generator[None]:
    try:
        yield
    except RunAppUnavailableError as ex:
        if resource_access:
            raise Forbidden("resource_not_authorized") from ex
        raise NotFound("app not found") from ex
    except RunCallerMissingError as ex:
        if resource_access:
            raise Forbidden("resource_not_authorized") from ex
        raise Unauthorized("caller not found") from ex
    except WorkflowNotFoundError as ex:
        raise NotFound(str(ex)) from ex
    except (IsDraftWorkflowError, WorkflowIdFormatError) as ex:
        raise BadRequest(str(ex)) from ex
    except TriggerWorkflowServiceModeUnavailableServiceError as caught_error:
        raise TriggerWorkflowServiceModeUnavailableError() from caught_error
    except services.errors.conversation.ConversationNotExistsError as caught_error:
        raise NotFound("Conversation Not Exists.") from caught_error
    except services.errors.conversation.ConversationCompletedError as caught_error:
        raise ConversationCompletedError() from caught_error
    except services.errors.app_model_config.AppModelConfigBrokenError as caught_error:
        logger.exception("App model config broken.")
        raise AppUnavailableError() from caught_error
    except ProviderTokenNotInitError as ex:
        raise ProviderNotInitializeError(ex.description) from ex
    except QuotaExceededError as caught_error:
        raise ProviderQuotaExceededError() from caught_error
    except ModelCurrentlyNotSupportError as caught_error:
        raise ProviderModelCurrentlyNotSupportError() from caught_error
    except AppInvokeQuotaExceededError as caught_error:
        # App concurrency limit. Without this it falls through to the bare `except Exception`
        # below and surfaces as a 500. Render as the canonical 429 (code "too_many_requests");
        # the source message is dropped since it carries internal detail (client_id / limits).
        raise TooManyRequests() from caught_error
    except InvokeRateLimitError as ex:
        raise InvokeRateLimitHttpError(ex.description) from ex
    except InvokeError as e:
        raise CompletionRequestError(e.description) from e
    except TestCredentialNotReadyError as caught_error:
        raise TestCredentialsNotReady.listing(caught_error) from caught_error
    except WorkflowNotPublishedError as caught_error:
        raise AppNotPublished() from caught_error
    except ValueError as caught_error:
        logger.warning("run input refused by the service.", exc_info=True)
        raise BadRequest(_INVALID_RUN_INPUT) from caught_error
    except HTTPException:
        raise
    except Exception as caught_error:
        logger.exception("internal server error.")
        raise InternalServerError() from caught_error


# A job is found only by its owner, so the job routes need no web-access check: a draft test has none.
JOB_GUARDS: Final = (
    CheckSubject(allowed=(AccountSubject, ExternalSsoSubject, ResourceAccessSubject)),
    CheckAppApiEnabled(),
    CheckWorkspaceMember(),
    CheckScope(Scope.APPS_RUN),
)
RUN_GUARDS: Final = (*JOB_GUARDS, CheckAppAccess())
_DRAFT_FORM_NOTE: Final = "A human-input pause in a draft run cannot be resumed over openapi."
_STREAM_RESULT: Final = (
    200,
    EventStreamResponse,
    "Run result (SSE stream); with X-Dify-Stream-Result: job, the job's state (JobState)",
)
REPLY_HINT_SUMMARY: Final = "Reply in this conversation"
_CONVERSATION_FIELD: Final = "conversation_id"


def job_owner(ctx: AppCallerContext) -> JobOwner:
    """Name the caller that owns the jobs of this request.

    Precondition: the guards admitted the caller for the app.
    Postcondition: an owner matching only this caller in this app.
    """
    return JobOwner(
        tenant_id=ctx.tenant_id,
        app_id=ctx.app_id,
        caller_role=ctx.caller_role,
        caller_id=ctx.caller_id,
    )


def generate_args(ctx: AppCallerContext, payload: RunPayloadBase, *, exclude: Collection[str] = ()) -> dict[str, Any]:
    args = payload.model_dump(exclude={"files", "attachments", *exclude}, exclude_none=True)
    uploader = ctx.uploader
    args["inputs"] = merge_files(payload.inputs, payload.files, uploader=uploader)
    if payload.attachments:
        args["files"] = materialize(payload.attachments, uploader=uploader)
    return args


def require_mode(mode: str, *modes: AppMode) -> None:
    """In the handler, not a guard: an external caller the access check refuses must not learn the app's mode."""
    if mode not in modes:
        raise AppModeMismatch()


def reply_hint(*, op: str, app_id: str, conversation_id: str) -> Hint:
    """The next step after an answer: run op again in the same conversation.

    Precondition: op takes a conversation (``takes_reply``).
    Postcondition: a hint whose input names the app and the conversation, with the query unknown and no inputs.
    """
    return Hint(
        summary=REPLY_HINT_SUMMARY,
        op=op,
        input={"app_id": app_id, _CONVERSATION_FIELD: conversation_id, "query": None, "inputs": {}},
    )


def with_reply_hints(events: Iterable[str], *, op: str, app_id: str) -> Generator[str]:
    def build(event: Mapping[str, Any]) -> list[Hint]:
        return [reply_hint(op=op, app_id=app_id, conversation_id=reply_conversation_id(event))]

    return attach_stream_hints(events, event=MESSAGE_END_EVENT, build=build)


HintLayer = Callable[[Iterable[str], str, str], Generator[str]]


def _reply_layer(events: Iterable[str], op: str, app_id: str) -> Generator[str]:
    return with_reply_hints(events, op=op, app_id=app_id)


def _form_layer(events: Iterable[str], op: str, app_id: str) -> Generator[str]:
    return with_form_hints(events, app_id=app_id)


@dataclass(frozen=True, slots=True, kw_only=True)
class _RunRoute:
    """What differs between the per-mode run routes; `_run_api` builds the Resource from it.

    `hints` apply innermost first, so a stream wrapped in (reply, form) has form hints outermost.
    """

    resource: str
    segment: str
    op: str
    summary: str
    payload: type[RunPayloadBase]
    modes: tuple[AppMode, ...]
    hints: tuple[HintLayer, ...] = ()
    examples: tuple[Example, ...] = ()
    invoke_from: InvokeFrom = InvokeFrom.OPENAPI
    # Chat, agent-chat and completion runs cannot run as a job, so the MCP tools do not offer them.
    mcp: bool = True

    @property
    def draft(self) -> bool:
        return self.invoke_from is InvokeFrom.DEBUGGER

    @property
    def requirements(self) -> tuple[Requirement, ...]:
        """Draft runs are account-only, so their guards check the mode before RBAC as other account routes do."""
        if self.draft:
            return account_app_guards(
                RBACPermission.APP_TEST_AND_RUN, scope=Scope.APPS_RUN, roles=EDITOR_ROLES, modes=self.modes
            )
        return RUN_GUARDS


_RUN_ROUTES: Final = (
    _RunRoute(
        resource="WorkflowRunApi",
        segment="workflow",
        op="run.console_app.workflow",
        summary="Run a workflow app; streams workflow events",
        payload=WorkflowRunPayload,
        modes=(AppMode.WORKFLOW,),
        hints=(_form_layer,),
        examples=(
            Example(
                title="Run a workflow with two variables",
                input={"app_id": "<app_id>", "inputs": {"topic": "quarterly report", "language": "en"}},
            ),
            Example(
                title="Run a workflow with a local file variable",
                input={"app_id": "<app_id>", "files": {"document": "./report.pdf"}},
            ),
            Example(
                title="Run a workflow with a list of local files for a file-list variable",
                input={"app_id": "<app_id>", "files": {"pages": ["./page-1.png", "./page-2.png"]}},
            ),
            Example(
                title="Run a pinned published workflow version",
                input={"app_id": "<app_id>", "workflow_id": "<workflow_id>"},
            ),
        ),
    ),
    _RunRoute(
        resource="ChatRunApi",
        segment="chat",
        op="run.console_app.chat",
        summary="Run a chat or agent-chat app; streams message events",
        payload=ChatRunPayload,
        modes=(AppMode.CHAT, AppMode.AGENT_CHAT),
        mcp=False,
        hints=(_reply_layer,),
        examples=(
            Example(
                title="Start a new conversation",
                input={"app_id": "<app_id>", "query": "Summarise the latest release"},
            ),
            Example(
                title="Reply in an existing conversation",
                input={
                    "app_id": "<app_id>",
                    "query": "Make it shorter",
                    "conversation_id": "<conversation_id>",
                },
            ),
            Example(
                title="Ask about a local file attached to the message",
                input={
                    "app_id": "<app_id>",
                    "query": "What is in this file?",
                    "attachments": ["./report.pdf"],
                },
            ),
            Example(
                title="Fill a file variable with a local file",
                input={"app_id": "<app_id>", "query": "Summarise the document", "files": {"document": "./report.pdf"}},
            ),
        ),
    ),
    _RunRoute(
        resource="AdvancedChatRunApi",
        segment="advanced-chat",
        op="run.console_app.advanced_chat",
        summary="Run an advanced-chat (chatflow) app; streams message and workflow events",
        payload=AdvancedChatRunPayload,
        modes=(AppMode.ADVANCED_CHAT,),
        hints=(_reply_layer, _form_layer),
        examples=(
            Example(
                title="Start a new conversation",
                input={"app_id": "<app_id>", "query": "Summarise the latest release"},
            ),
            Example(
                title="Reply in an existing conversation",
                input={
                    "app_id": "<app_id>",
                    "query": "Make it shorter",
                    "conversation_id": "<conversation_id>",
                },
            ),
            Example(
                title="Fill a file variable with a local file",
                input={"app_id": "<app_id>", "query": "Summarise the document", "files": {"document": "./report.pdf"}},
            ),
        ),
    ),
    _RunRoute(
        resource="CompletionRunApi",
        segment="completion",
        op="run.console_app.completion",
        summary="Run a completion app; streams message events",
        payload=CompletionRunPayload,
        modes=(AppMode.COMPLETION,),
        mcp=False,
        examples=(
            Example(
                title="Run a completion app with its variables",
                input={"app_id": "<app_id>", "inputs": {"text": "The quick brown fox"}},
            ),
            Example(
                title="Run a completion app with prompt text",
                input={"app_id": "<app_id>", "query": "Write a haiku about the sea"},
            ),
            Example(
                title="Fill a file variable with a local file",
                input={"app_id": "<app_id>", "files": {"document": "./report.pdf"}},
            ),
        ),
    ),
    _RunRoute(
        resource="WorkflowDraftRunApi",
        segment="draft/workflow",
        op="test.console_app.workflow",
        summary="Test-run the draft of a workflow app; streams workflow events. " + _DRAFT_FORM_NOTE,
        payload=DraftWorkflowRunPayload,
        modes=(AppMode.WORKFLOW,),
        examples=(
            Example(title="Test the draft with one input", input={"app_id": "<app_id>", "inputs": {"topic": "test"}}),
            Example(
                title="Test the draft with a local file variable",
                input={"app_id": "<app_id>", "files": {"document": "./report.pdf"}},
            ),
        ),
        invoke_from=InvokeFrom.DEBUGGER,
    ),
    _RunRoute(
        resource="AdvancedChatDraftRunApi",
        segment="draft/advanced-chat",
        op="test.console_app.advanced_chat",
        summary="Test-run the draft of an advanced-chat app; streams message and workflow events. " + _DRAFT_FORM_NOTE,
        payload=ChatRunPayload,
        modes=(AppMode.ADVANCED_CHAT,),
        hints=(_reply_layer,),
        examples=(
            Example(title="Test the draft with one message", input={"app_id": "<app_id>", "query": "hello"}),
            Example(
                title="Test the draft with a local file variable",
                input={"app_id": "<app_id>", "query": "Summarise the document", "files": {"document": "./report.pdf"}},
            ),
        ),
        invoke_from=InvokeFrom.DEBUGGER,
    ),
)

_DRAFT_TEST_ROUTES: Final = {mode: route for route in _RUN_ROUTES if route.draft for mode in route.modes}
_REPLY_OPS: Final = frozenset(route.op for route in _RUN_ROUTES if _CONVERSATION_FIELD in route.payload.model_fields)


def takes_reply(op: str) -> bool:
    """Postcondition: true when op is a run whose input takes a conversation, so a reply can continue it."""
    return op in _REPLY_OPS


def draft_test_hint(mode: AppMode, *, app_id: str, summary: str) -> Hint:
    """Test-run the draft of an app in `mode`, every required field of that route's payload null."""
    route = _DRAFT_TEST_ROUTES[mode]
    required = {name: None for name, field in route.payload.model_fields.items() if field.is_required()}
    return Hint(summary=summary, op=route.op, input={"app_id": app_id} | required)


def _run_api(route: _RunRoute) -> type[Resource]:
    @endpoint(
        op=route.op,
        context="app_caller",
        pat_policy=PersonalAccessTokenPolicy.RESOURCE_CALLS,
        mcp=route.mcp,
        kind=Kind.SSE,
        summary=route.summary,
        requirements=route.requirements,
        body=route.payload,
        examples=route.examples,
        returns=_STREAM_RESULT,
    )
    def post(
        self: Resource, ctx: AppCallerContext, app_id: str, *, body: RunPayloadBase, plan: RunPlan | None = None
    ) -> Iterable[str]:
        """Run the app and hand back its frames.

        Precondition: the route's guards admitted the caller for the app.
        Postcondition: the run's SSE frames with the route's hint layers, after the run was accepted and audited;
        the service's errors are raised as HTTP errors and nothing is audited.
        """
        if not route.draft:
            require_mode(ctx.mode, *route.modes)
        args = generate_args(ctx, body)
        with _translate_service_errors(resource_access=ctx.resource_access):
            stream = application_services().openapi_runs.generate(
                owner=job_owner(ctx),
                mode=AppMode.value_of(ctx.mode),
                resource_access=ctx.resource_access,
                args=args,
                invoke_from=route.invoke_from,
                plan=plan,
            )
        # Jobs build their own hints from the final state. Keep ownership of the raw stream so a failure
        # before the first read can close the generator and release its concurrency slot.
        if plan is not None:
            return stream
        for layer in route.hints:
            stream = layer(stream, route.op, ctx.app_id)
        return stream

    resource = type(route.resource, (Resource,), {"post": post, "__module__": __name__})
    return openapi_ns.route(f"/apps/<string:app_id>/{route.segment}:run")(resource)


(
    WorkflowRunApi,
    ChatRunApi,
    AdvancedChatRunApi,
    CompletionRunApi,
    WorkflowDraftRunApi,
    AdvancedChatDraftRunApi,
) = (_run_api(route) for route in _RUN_ROUTES)


@openapi_ns.route("/apps/<string:app_id>/runs/<string:run_id>:stop")
class AppRunStopApi(Resource):
    @endpoint(
        op="stop.run",
        context="app_caller",
        pat_policy=PersonalAccessTokenPolicy.RESOURCE_CALLS,
        kind=Kind.OBJECT,
        effect=Effect.DESTRUCTIVE,
        summary="Stop a running or paused run of a workflow or advanced-chat app",
        examples=(Example(title="Stop a run", input={"app_id": "<app_id>", "run_id": "<run_id>"}),),
        requirements=RUN_GUARDS,
        returns=(200, TaskStopResponse, "Run stopped"),
    )
    def post(self, ctx: AppCallerContext, app_id: str, run_id: str):
        require_mode(ctx.mode, *GRAPH_MODES)
        outcome = application_services().app_tasks.stop_workflow_run(
            tenant_id=ctx.tenant_id,
            app_id=ctx.app_id,
            run_id=require_uuid(run_id, not_found=RunNotFound),
            app_mode=AppMode.value_of(ctx.mode),
            caller_role=ctx.caller_role,
            caller_id=ctx.caller_id,
        )
        if outcome == WorkflowStopOutcome.NOT_FOUND:
            raise RunNotFound()
        if outcome == WorkflowStopOutcome.NOT_STOPPABLE:
            raise RunNotStoppable()
        return TaskStopResponse(result="success")


@openapi_ns.route("/apps/<string:app_id>/tasks/<string:task_id>:stop")
class AppTaskStopApi(Resource):
    @endpoint(
        op="stop.task",
        context="app_caller",
        pat_policy=PersonalAccessTokenPolicy.RESOURCE_CALLS,
        kind=Kind.OBJECT,
        effect=Effect.DESTRUCTIVE,
        summary=(
            "Stop a streaming reply of a chat, agent-chat or completion app; "
            "`task_id` is the stream's task_id. An unknown task id is accepted"
        ),
        examples=(Example(title="Stop a streaming reply", input={"app_id": "<app_id>", "task_id": "<task_id>"}),),
        requirements=RUN_GUARDS,
        returns=(200, TaskStopResponse, "Task stopped"),
    )
    def post(self, ctx: AppCallerContext, app_id: str, task_id: str):
        require_mode(ctx.mode, *MESSAGE_MODES)
        if not application_services().app_tasks.stop_message_task(
            task_id=task_id, caller_role=ctx.caller_role, caller_id=ctx.caller_id
        ):
            raise NotFound("Task not found")
        return TaskStopResponse(result="success")
