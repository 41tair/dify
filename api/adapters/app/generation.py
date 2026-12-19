from __future__ import annotations

import logging
import threading
import uuid
from collections.abc import Callable, Iterator, Mapping
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from adapters.app_rate_limit import RateLimit, configured_request_limit
from configs import dify_config
from core.app.apps.advanced_chat.app_generator import AdvancedChatAppGenerator
from core.app.apps.agent_app.app_generator import AgentAppGenerator
from core.app.apps.agent_chat.app_generator import AgentChatAppGenerator
from core.app.apps.chat.app_generator import ChatAppGenerator
from core.app.apps.completion.app_generator import CompletionAppGenerator
from core.app.apps.message_based_app_generator import MessageBasedAppGenerator
from core.app.apps.workflow.app_generator import WorkflowAppGenerator
from core.app.layers.pause_state_persist_layer import PauseStateLayerConfig
from enums import QuotaType
from extensions.otel import AppGenerateHandler, trace_span
from libs.datetime_utils import naive_utc_now
from models.model import Account, App, AppMode, EndUser
from models.workflow import Workflow
from repositories.workflow import version_repository
from runtime_contracts.generation import InvokeFrom
from runtime_contracts.workflow_execution import ContainerNodeRunArgs
from services.app.generation_limits import run_with_generation_limits
from services.app.service_api_admission import require_service_api_end_user_workflow_access
from services.consumer_service import CONSUMER_APP_MODES
from services.end_user_connection_execution_adapters import (
    prepare_installed_connection_execution,
    prepare_web_connection_execution,
)
from services.errors.app import (
    TriggerWorkflowServiceModeUnavailableError,
    WorkflowIdFormatError,
    WorkflowNotFoundError,
    WorkflowNotPublishedError,
)
from services.knowledge.retrieval.retrieval import KnowledgeRetriever
from services.quota_service import QuotaService
from services.workflow.reference import WorkflowRef
from services.workflow_execution_identity import build_workflow_execution_identity
from services.workflow_run_agg import WorkflowRunAgg
from services.workflow_test_execution import require_workflow_test_credentials
from tasks.app_generate.workflow_execute_task import AppExecutionParams, workflow_based_app_execution_task

logger = logging.getLogger(__name__)

SSE_TASK_START_FALLBACK_MS = 200
_MANUAL_WORKFLOW_INVOKE_SOURCES = frozenset(
    {
        InvokeFrom.OPENAPI,
        InvokeFrom.SERVICE_API,
        InvokeFrom.WEB_APP,
    }
)


def _release_session_connection(session: Session) -> None:
    """Return the caller session's pooled connection while keeping its loaded rows usable.

    Invariant: the caller's session must not hold a pooled connection while a blocking run
    executes. The run lasts as long as the workflow and opens its own sessions, so a held
    connection is pinned for the whole run and each in-flight request needs a second one.
    Once in-flight requests reach the pool capacity none of them can proceed.

    Precondition: ``session`` holds only the reads done to resolve the workflow.
    Postcondition: ``session`` is outside a transaction and its connection is back in the
    pool; rows it loaded stay attached and unexpired; its ``expire_on_commit`` setting is
    restored on success and on failure.
    """
    expire_on_commit = session.expire_on_commit
    session.expire_on_commit = False
    try:
        session.commit()
    finally:
        session.expire_on_commit = expire_on_commit


def run_app_generation(
    *,
    tenant_id: str,
    app_id: str,
    max_active_requests: int | None,
    streaming: bool,
    dispatch: Callable[[], Iterator[str] | Mapping[str, Any]],
):
    """Charge and wrap each accepted generation once. A live stream releases the slot on close."""
    return run_with_generation_limits(
        tenant_id=tenant_id,
        reserve=lambda: QuotaService.reserve(QuotaType.WORKFLOW, tenant_id),
        limiter=lambda: RateLimit(app_id, configured_request_limit(max_active_requests)),
        streaming=streaming,
        action=lambda slots, request_id: slots.generate(dispatch(), request_id),
    )


class AppGenerateService:
    def __init__(self, *, knowledge_retrieval: KnowledgeRetriever, sessions: sessionmaker[Session]) -> None:
        """Use the runtime's database for pause persistence, independent of any Flask request."""
        self._sessions = sessions
        self._knowledge_retrieval = knowledge_retrieval

    @staticmethod
    def _build_streaming_task_on_subscribe(
        start_task: Callable[[], None],
    ) -> Callable[[], None]:
        """
        Build a subscription callback that starts the background task on first subscribe.

        Pub/Sub transports also use a short fallback timer so the task still runs if the
        client never connects. Streams rely on their prepared delivery boundary instead.
        """
        started = False
        lock = threading.Lock()

        def _try_start() -> bool:
            nonlocal started
            with lock:
                if started:
                    return True
                try:
                    start_task()
                except Exception:
                    logger.exception("Failed to enqueue streaming task")
                    return False
                started = True
                return True

        if dify_config.PUBSUB_REDIS_CHANNEL_TYPE == "streams":

            def _on_subscribe_streams() -> None:
                _try_start()

            return _on_subscribe_streams

        timer = threading.Timer(SSE_TASK_START_FALLBACK_MS / 1000.0, _try_start)
        timer.daemon = True
        timer.start()

        def _on_subscribe() -> None:
            if _try_start():
                timer.cancel()

        return _on_subscribe

    @trace_span(AppGenerateHandler)
    def generate(
        self,
        app_model: App,
        user: Account | EndUser,
        args: Mapping[str, Any],
        invoke_from: InvokeFrom,
        *,
        session: Session,
        streaming: bool = True,
        root_node_id: str | None = None,
        streamed_run_id: str | None = None,
        stream_idle_timeout: float | None = None,
    ):
        """
        App Content Generate
        Record personal use only after an Account-linked Browser WebApp request
        is accepted. Rejected requests and other invocation sources do not record
        use; preference failures do not change the accepted execution result.
        :param app_model: app model
        :param user: user
        :param args: args
        :param invoke_from: invoke from
        :param streaming: streaming
        :param streamed_run_id: the run id of a streamed workflow or chatflow run; a fresh uuid4 when None
        :param stream_idle_timeout: seconds a streamed workflow or chatflow run's stream may stay silent before it
            ends; core's default when None
        :return:
        """
        used_at = naive_utc_now()
        result = run_app_generation(
            tenant_id=app_model.tenant_id,
            app_id=app_model.id,
            max_active_requests=app_model.max_active_requests,
            streaming=streaming,
            dispatch=lambda: self._dispatch_generate(
                app_model=app_model,
                user=user,
                args=args,
                invoke_from=invoke_from,
                streaming=streaming,
                root_node_id=root_node_id,
                session=session,
                streamed_run_id=streamed_run_id,
                stream_idle_timeout=stream_idle_timeout,
            ),
        )
        if (
            invoke_from == InvokeFrom.WEB_APP
            and isinstance(user, EndUser)
            and user.account_id is not None
            and app_model.mode in CONSUMER_APP_MODES
        ):
            from extensions.ext_application_services import application_services
            from services.consumer_service import ConsumerIdentity

            try:
                application_services().consumer.record_usage(
                    ConsumerIdentity(user.account_id),
                    tenant_id=app_model.tenant_id,
                    app_id=app_model.id,
                    end_user_id=user.id,
                    used_at=used_at,
                )
            except Exception:
                # A preference write must not fail an already accepted execution.
                logger.warning("Failed to record personal WebApp usage for App %s", app_model.id)
        return result

    def _dispatch_generate(
        self,
        *,
        app_model: App,
        user: Account | EndUser,
        args: Mapping[str, Any],
        invoke_from: InvokeFrom,
        streaming: bool,
        root_node_id: str | None,
        session: Session,
        streamed_run_id: str | None = None,
        stream_idle_timeout: float | None = None,
    ):
        # Passed only when given, so every other caller makes the call it made before.
        idle_timeout = {} if stream_idle_timeout is None else {"idle_timeout": stream_idle_timeout}
        effective_mode = (
            AppMode.AGENT_CHAT
            if app_model.mode != AppMode.AGENT_CHAT and app_model.is_agent_with_session(session=session)
            else app_model.mode
        )
        match effective_mode:
            case AppMode.COMPLETION:
                return CompletionAppGenerator.convert_to_event_stream(
                    CompletionAppGenerator(knowledge_retrieval=self._knowledge_retrieval).generate(
                        session=session,
                        app_model=app_model,
                        user=user,
                        args=args,
                        invoke_from=invoke_from,
                        streaming=streaming,
                    ),
                )
            case AppMode.AGENT_CHAT:
                return AgentChatAppGenerator.convert_to_event_stream(
                    AgentChatAppGenerator(
                        execution_driver=WorkflowRunAgg.run,
                        knowledge_retrieval=self._knowledge_retrieval,
                    ).generate(
                        session=session,
                        app_model=app_model,
                        user=user,
                        args=args,
                        invoke_from=invoke_from,
                        streaming=streaming,
                    ),
                )
            case AppMode.AGENT:
                return AgentAppGenerator.convert_to_event_stream(
                    AgentAppGenerator().generate(
                        app_model=app_model,
                        user=user,
                        args=args,
                        invoke_from=invoke_from,
                        session=session,
                        streaming=streaming,
                    ),
                )
            case AppMode.CHAT:
                return ChatAppGenerator.convert_to_event_stream(
                    ChatAppGenerator(knowledge_retrieval=self._knowledge_retrieval).generate(
                        session=session,
                        app_model=app_model,
                        user=user,
                        args=args,
                        invoke_from=invoke_from,
                        streaming=streaming,
                    ),
                )
            case AppMode.ADVANCED_CHAT | AppMode.WORKFLOW:
                workflow_id = (
                    None if invoke_from in {InvokeFrom.WEB_APP, InvokeFrom.EXPLORE} else args.get("workflow_id")
                )
                workflow = self._get_workflow(app_model, invoke_from, workflow_id, session=session)
                if invoke_from == InvokeFrom.DEBUGGER:
                    if not isinstance(user, Account):
                        raise ValueError("Builder tests require an Account.")
                    require_workflow_test_credentials(
                        app=app_model,
                        user=user,
                        workflow=workflow,
                        node_id=None,
                    )
                if effective_mode == AppMode.WORKFLOW:
                    self._ensure_workflow_service_mode_available(workflow=workflow, invoke_from=invoke_from)
                workflow_run_id = str(uuid.uuid4())
                connection_context = (
                    prepare_web_connection_execution(app=app_model, user=user, workflow=workflow, args=args)
                    if invoke_from == InvokeFrom.WEB_APP
                    else prepare_installed_connection_execution(app=app_model, user=user, workflow=workflow, args=args)
                    if invoke_from == InvokeFrom.EXPLORE
                    else None
                )
                if invoke_from in {InvokeFrom.WEB_APP, InvokeFrom.EXPLORE}:
                    args = {
                        key: value
                        for key, value in args.items()
                        if key
                        not in {
                            "workflow_id",
                            "connection_revision",
                            "connections",
                            "_installed_app_id",
                            "_installed_workspace_id",
                        }
                    }
                if streaming:
                    payload = AppExecutionParams.new(
                        app_model=app_model,
                        workflow=workflow,
                        connection_context=connection_context,
                        user=user,
                        args=args,
                        invoke_from=invoke_from,
                        streaming=True,
                        call_depth=0,
                        workflow_run_id=streamed_run_id or workflow_run_id,
                        root_node_id=root_node_id if effective_mode == AppMode.WORKFLOW else None,
                    )
                    payload_json = payload.model_dump_json()

                    def start_task() -> None:
                        workflow_based_app_execution_task.delay(payload_json)

                    on_subscribe = self._build_streaming_task_on_subscribe(start_task)
                    if effective_mode == AppMode.ADVANCED_CHAT:
                        return AdvancedChatAppGenerator.convert_to_event_stream(
                            AdvancedChatAppGenerator.retrieve_events(
                                effective_mode, payload.workflow_run_id, on_subscribe=on_subscribe, **idle_timeout
                            )
                        )
                    return WorkflowAppGenerator.convert_to_event_stream(
                        MessageBasedAppGenerator.retrieve_events(
                            effective_mode, payload.workflow_run_id, on_subscribe=on_subscribe, **idle_timeout
                        )
                    )

                pause_config = PauseStateLayerConfig(
                    session_factory=self._sessions,
                    state_owner_user_id=workflow.created_by,
                )
                if effective_mode == AppMode.ADVANCED_CHAT:
                    advanced_generator = AdvancedChatAppGenerator(
                        execution_driver=WorkflowRunAgg.run,
                        knowledge_retrieval=self._knowledge_retrieval,
                    )
                    return advanced_generator.convert_to_event_stream(
                        advanced_generator.generate(
                            app_model=app_model,
                            workflow=workflow,
                            connection_context=connection_context,
                            user=user,
                            args=args,
                            invoke_from=invoke_from,
                            workflow_run_id=workflow_run_id,
                            streaming=False,
                            pause_state_config=pause_config,
                            session=session,
                        )
                    )
                # A blocking run executes inside this call and opens its own sessions.
                _release_session_connection(session)
                return WorkflowAppGenerator.convert_to_event_stream(
                    WorkflowAppGenerator(
                        execution_driver=WorkflowRunAgg.run,
                        knowledge_retrieval=self._knowledge_retrieval,
                    ).generate(
                        app_model=app_model,
                        workflow=workflow,
                        connection_context=connection_context,
                        user=user,
                        execution_identity=build_workflow_execution_identity(user),
                        args=args,
                        invoke_from=invoke_from,
                        streaming=False,
                        root_node_id=root_node_id,
                        workflow_run_id=workflow_run_id,
                        call_depth=0,
                        pause_state_config=pause_config,
                    ),
                )
            case _:
                raise ValueError(f"Invalid app mode {app_model.mode}")

    @staticmethod
    def _ensure_workflow_service_mode_available(*, workflow: Workflow, invoke_from: InvokeFrom) -> None:
        if invoke_from in _MANUAL_WORKFLOW_INVOKE_SOURCES and workflow.has_trigger_node():
            raise TriggerWorkflowServiceModeUnavailableError()

    def generate_single_iteration(
        self,
        app_model: App,
        user: Account,
        node_id: str,
        args: ContainerNodeRunArgs,
        *,
        session: Session,
        streaming: bool = True,
    ):
        """Dispatch an admitted debugger request for an account and its app.

        Resolve the draft and check credentials before validating container inputs.
        Return the generated response or propagate failures without starting another run.
        """
        match app_model.mode:
            case AppMode.COMPLETION | AppMode.CHAT | AppMode.AGENT_CHAT:
                raise ValueError(f"Invalid app mode {app_model.mode}")
            case AppMode.ADVANCED_CHAT:
                workflow = self._get_workflow(app_model, InvokeFrom.DEBUGGER, session=session)
                require_workflow_test_credentials(
                    app=app_model,
                    user=user,
                    workflow=workflow,
                    node_id=node_id,
                )
                return AdvancedChatAppGenerator.convert_to_event_stream(
                    AdvancedChatAppGenerator(
                        execution_driver=WorkflowRunAgg.run,
                        knowledge_retrieval=self._knowledge_retrieval,
                    ).single_iteration_generate(
                        app_model=app_model,
                        workflow=workflow,
                        node_id=node_id,
                        user=user,
                        args=args,
                        streaming=streaming,
                        session=session,
                    )
                )
            case AppMode.WORKFLOW:
                workflow = self._get_workflow(app_model, InvokeFrom.DEBUGGER, session=session)
                require_workflow_test_credentials(
                    app=app_model,
                    user=user,
                    workflow=workflow,
                    node_id=node_id,
                )
                return AdvancedChatAppGenerator.convert_to_event_stream(
                    WorkflowAppGenerator(
                        execution_driver=WorkflowRunAgg.run,
                        knowledge_retrieval=self._knowledge_retrieval,
                    ).single_iteration_generate(
                        app_model=app_model,
                        workflow=workflow,
                        node_id=node_id,
                        user=user,
                        execution_identity=build_workflow_execution_identity(user),
                        args=args,
                        streaming=streaming,
                        session=session,
                    )
                )
            case AppMode.CHANNEL | AppMode.RAG_PIPELINE:
                raise ValueError(f"Invalid app mode {app_model.mode}")
            case _:
                raise ValueError(f"Invalid app mode {app_model.mode}")

    def generate_single_loop(
        self,
        app_model: App,
        user: Account,
        node_id: str,
        args: ContainerNodeRunArgs,
        *,
        session: Session,
        streaming: bool = True,
    ):
        """Dispatch an admitted debugger request for an account and its app.

        Resolve the draft and check credentials before validating container inputs.
        Return the generated response or propagate failures without starting another run.
        """
        match app_model.mode:
            case AppMode.COMPLETION | AppMode.CHAT | AppMode.AGENT_CHAT:
                raise ValueError(f"Invalid app mode {app_model.mode}")
            case AppMode.ADVANCED_CHAT:
                workflow = self._get_workflow(app_model, InvokeFrom.DEBUGGER, session=session)
                require_workflow_test_credentials(
                    app=app_model,
                    user=user,
                    workflow=workflow,
                    node_id=node_id,
                )
                return AdvancedChatAppGenerator.convert_to_event_stream(
                    AdvancedChatAppGenerator(
                        execution_driver=WorkflowRunAgg.run,
                        knowledge_retrieval=self._knowledge_retrieval,
                    ).single_loop_generate(
                        app_model=app_model,
                        workflow=workflow,
                        node_id=node_id,
                        user=user,
                        args=args,
                        streaming=streaming,
                        session=session,
                    )
                )
            case AppMode.WORKFLOW:
                workflow = self._get_workflow(app_model, InvokeFrom.DEBUGGER, session=session)
                require_workflow_test_credentials(
                    app=app_model,
                    user=user,
                    workflow=workflow,
                    node_id=node_id,
                )
                return AdvancedChatAppGenerator.convert_to_event_stream(
                    WorkflowAppGenerator(
                        execution_driver=WorkflowRunAgg.run,
                        knowledge_retrieval=self._knowledge_retrieval,
                    ).single_loop_generate(
                        app_model=app_model,
                        workflow=workflow,
                        node_id=node_id,
                        user=user,
                        execution_identity=build_workflow_execution_identity(user),
                        args=args,
                        streaming=streaming,
                        session=session,
                    )
                )
            case AppMode.CHANNEL | AppMode.RAG_PIPELINE:
                raise ValueError(f"Invalid app mode {app_model.mode}")
            case _:
                raise ValueError(f"Invalid app mode {app_model.mode}")

    @staticmethod
    def _get_workflow(
        app_model: App,
        invoke_from: InvokeFrom,
        workflow_id: str | None = None,
        *,
        session: Session,
    ) -> Workflow:
        """Select an owned workflow and validate its Service API execution policy.

        Use the caller's session and the requested published version, or the
        app's draft for Debugger and current publication otherwise. Return the
        selected workflow unchanged. Invalid/missing versions retain their
        existing errors; Service API personal-auth graphs are rejected before
        any graph execution or streaming task is scheduled.
        """
        # If workflow_id is specified, get the specific workflow version
        if workflow_id:
            try:
                _ = uuid.UUID(workflow_id)
            except ValueError as caught_error:
                raise WorkflowIdFormatError(f"Invalid workflow_id format: '{workflow_id}'. ") from caught_error
            workflow = version_repository.find_published_version(
                session, WorkflowRef(app_model.tenant_id, app_model.id, workflow_id)
            )
            if not workflow:
                raise WorkflowNotFoundError(f"Workflow not found with id: {workflow_id}")
        elif invoke_from == InvokeFrom.DEBUGGER:
            # fetch draft workflow by app_model
            workflow = version_repository.find_draft_workflow(
                session, tenant_id=app_model.tenant_id, app_id=app_model.id
            )

            if not workflow:
                raise ValueError("Workflow not initialized")
        else:
            # fetch published workflow by app_model
            workflow = version_repository.active_version(session, app_model)

            if not workflow:
                raise WorkflowNotPublishedError()

        if invoke_from == InvokeFrom.SERVICE_API:
            require_service_api_end_user_workflow_access(workflow.graph_dict)

        return workflow
