from datetime import datetime
from typing import override
from unittest.mock import ANY, MagicMock, create_autospec

import pytest
from sqlalchemy.orm import Session, sessionmaker

from adapters.workflow import run_history as service_module
from adapters.workflow.run_history import WorkflowRunHistory
from domain.human_input.pause_reason import HumanInputRequired
from domain.workflow.tool_execution import WORKFLOW_TOOL_INVOCATION_ID_KEY, WORKFLOW_TOOL_ROOT_APP_ID_KEY
from graphon.entities.pause_reason import SchedulingPause
from graphon.enums import WorkflowExecutionStatus, WorkflowNodeExecutionStatus
from graphon.runtime import RuntimeState, VariablePool
from machinery.context import RequestContext
from models import WorkflowRun, WorkflowRunTriggeredFrom
from models.enums import CreatorUserRole
from models.workflow import WorkflowPause
from models.workflow import WorkflowType as ModelWorkflowType
from repositories.sqlalchemy_api_workflow_node_execution_repository import (
    DifyAPISQLAlchemyWorkflowNodeExecutionRepository,
)
from repositories.sqlalchemy_api_workflow_run_repository import (
    DifyAPISQLAlchemyWorkflowRunRepository,
    WorkflowRunPauseRecord,
    _PrivateWorkflowPauseEntity,
)
from services.rbac.contracts import AdmissionDecision
from services.workflow.run_queries import (
    SentExternalCancellation,
    WorkflowNodeExecutionTrace,
    WorkflowRunPauseDetails,
    WorkflowRunPausedNode,
)
from services.workflow_pause_service import WorkflowPauseSnapshot
from services.workflow_run_service import WorkflowRunService

"""Unit tests for the Console workflow-run application service."""


def _mocked_service(dependencies: tuple[MagicMock, MagicMock]) -> WorkflowRunService:
    node_executions, workflow_runs = dependencies
    return WorkflowRunService(
        source_access=lambda *_: AdmissionDecision.ALLOWED,
        app_web_url="",
        queries=WorkflowRunHistory(
            workflow_runs=workflow_runs,
            session_factory=sessionmaker(),
            node_executions=node_executions,
        ),
    )


class _CloseTrackingSession(Session):
    """Real Session that records whether its owner closed it."""

    closed = False

    @override
    def close(self) -> None:
        super().close()
        self.closed = True


def _workflow_run(
    *, run_id: str = "run-1", status: WorkflowExecutionStatus = WorkflowExecutionStatus.SUCCEEDED
) -> WorkflowRun:
    return WorkflowRun(
        id=run_id,
        tenant_id="tenant-1",
        app_id="app-1",
        workflow_id="workflow-1",
        type=ModelWorkflowType.CHAT,
        triggered_from=WorkflowRunTriggeredFrom.APP_RUN,
        version="1",
        graph="{}",
        inputs="{}",
        status=status,
        created_by_role=CreatorUserRole.ACCOUNT,
        created_by="account-1",
    )


class TestWorkflowRunServiceCases:
    @staticmethod
    @pytest.fixture
    def service_dependencies() -> tuple[MagicMock, MagicMock]:
        return MagicMock(), MagicMock()

    class TestWorkflowRunServiceQueries:
        def test_workflow_tool_details_require_the_root_app_run_and_hide_internal_correlation(
            self, service_dependencies: tuple[MagicMock, MagicMock], monkeypatch: pytest.MonkeyPatch
        ) -> None:
            node_executions, workflow_runs = service_dependencies
            service = _mocked_service(service_dependencies)
            workflow_runs.get_workflow_run_by_id.return_value = None
            context = _request_context()
            assert (
                service.get_workflow_tool_node_executions(
                    context, app_id="app-1", run_id="run-1", node_execution_id="parent-1"
                )
                is None
            )
            node_executions.get_workflow_tool_executions.assert_not_called()

            workflow_runs.get_workflow_run_by_id.return_value = _workflow_run()
            trace = WorkflowNodeExecutionTrace(
                id="execution-1",
                tenant_id="tenant-1",
                app_id="source-app",
                workflow_id="source-workflow",
                triggered_from="workflow-tool",
                created_by="account-1",
                process_data={
                    "answer": "approved",
                    WORKFLOW_TOOL_INVOCATION_ID_KEY: "invocation-1",
                    WORKFLOW_TOOL_ROOT_APP_ID_KEY: "app-1",
                },
            )
            assemble = create_autospec(service_module.assemble_workflow_node_execution_traces, return_value=[trace])
            monkeypatch.setattr(service_module, "assemble_workflow_node_execution_traces", assemble)
            result = service.get_workflow_tool_node_executions(
                context, app_id="app-1", run_id="run-1", node_execution_id="parent-1"
            )
            workflow_runs.get_workflow_run_by_id.assert_called_with(
                tenant_id="tenant-1", app_id="app-1", run_id="run-1"
            )
            node_executions.get_workflow_tool_executions.assert_called_once_with(
                tenant_id="tenant-1", workflow_run_id="run-1", parent_node_execution_id="parent-1"
            )
            assemble.assert_called_once_with(
                node_executions.get_workflow_tool_executions.return_value, node_executions, session=ANY
            )
            assert result == [trace]
            assert trace.process_data == {"answer": "approved"}

        def test_get_workflow_runs_count_should_forward_optional_filters(
            self,
            service_dependencies: tuple[MagicMock, MagicMock],
        ) -> None:
            _, workflow_runs = service_dependencies
            service = _mocked_service(service_dependencies)
            expected = {"total": 3, "succeeded": 2}
            workflow_runs.get_workflow_runs_count.return_value = expected

            result = service.get_workflow_runs_count(
                _request_context(),
                app_id="app-1",
                status="succeeded",
                time_range="7d",
                triggered_from=WorkflowRunTriggeredFrom.APP_RUN,
            )

            assert result == expected
            workflow_runs.get_workflow_runs_count.assert_called_once_with(
                tenant_id="tenant-1",
                app_id="app-1",
                triggered_from=WorkflowRunTriggeredFrom.APP_RUN,
                status="succeeded",
                time_range="7d",
            )

        @pytest.mark.parametrize("field", ["id", "tenant_id", "app_id"])
        def test_mismatched_run_cannot_expose_node_logs_or_cancellations(
            self, service_dependencies: tuple[MagicMock, MagicMock], field: str
        ) -> None:
            node_executions, workflow_runs = service_dependencies
            run = _workflow_run(status=WorkflowExecutionStatus.STOPPED)
            setattr(run, field, "foreign")
            workflow_runs.get_workflow_run_by_id.return_value = run

            result = _mocked_service(service_dependencies).get_workflow_run_node_executions(
                _request_context(), app_id="app-1", run_id="run-1"
            )

            assert result == []
            node_executions.get_executions_by_workflow_run.assert_not_called()
            workflow_runs.get_sent_external_cancellations.assert_not_called()

        def test_get_workflow_run_node_executions_projects_external_cancellations_into_agent_log_metadata(
            self,
            service_dependencies: tuple[MagicMock, MagicMock],
            monkeypatch: pytest.MonkeyPatch,
        ) -> None:
            node_executions, workflow_runs = service_dependencies
            service = _mocked_service(service_dependencies)
            workflow_run = _workflow_run(status=WorkflowExecutionStatus.STOPPED)
            workflow_run.tenant_id = "tenant-context"
            workflow_run.error = "Aborted: User requested stop"
            workflow_runs.get_workflow_run_by_id.return_value = workflow_run
            workflow_runs.get_sent_external_cancellations.return_value = {
                "exec-1": SentExternalCancellation(
                    invocation_id="inv-1",
                    external_task_id="task-072",
                    cancellation_state="confirmed",
                ),
                "exec-2": SentExternalCancellation(
                    invocation_id="inv-2",
                    external_task_id="task-073",
                    cancellation_state="unconfirmed",
                ),
            }
            root_trace = WorkflowNodeExecutionTrace(
                id="exec-1",
                tenant_id="tenant-context",
                app_id="app-1",
                workflow_id="workflow-1",
                triggered_from="workflow-run",
                created_by="account-1",
                status=WorkflowNodeExecutionStatus.PAUSED,
                process_data=None,
                execution_metadata={"agent_log": {"agent_id": "agent-1"}},
            )
            failed_trace = WorkflowNodeExecutionTrace(
                id="exec-2",
                tenant_id="tenant-context",
                app_id="app-1",
                workflow_id="workflow-1",
                triggered_from="workflow-run",
                created_by="account-1",
                status=WorkflowNodeExecutionStatus.FAILED,
                error="User requested stop",
                process_data=None,
                execution_metadata=None,
            )
            retry_trace = WorkflowNodeExecutionTrace(
                id="exec-1",
                tenant_id="tenant-context",
                app_id="app-1",
                workflow_id="workflow-1",
                triggered_from="workflow-run",
                created_by="account-1",
                retry_index=1,
                process_data=None,
                execution_metadata=None,
            )
            monkeypatch.setattr(
                service_module,
                "assemble_workflow_node_execution_traces",
                lambda *_args, **_kwargs: [retry_trace, root_trace, failed_trace],
            )

            result = service.get_workflow_run_node_executions(
                _request_context(workspace_id="tenant-context"),
                app_id="app-1",
                run_id="run-1",
            )

            assert result == [retry_trace, root_trace, failed_trace]
            workflow_runs.get_sent_external_cancellations.assert_called_once_with(
                tenant_id="tenant-context",
                app_id="app-1",
                run_id="run-1",
            )
            assert root_trace.status == WorkflowNodeExecutionStatus.FAILED
            assert root_trace.error == "Aborted: User requested stop"
            assert root_trace.process_data is None
            assert root_trace.execution_metadata == {
                "agent_log": {
                    "agent_id": "agent-1",
                    "invocation_id": "inv-1",
                    "external_task_id": "task-072",
                    "cancellation_state": "confirmed",
                    "cancel_request_sent": True,
                }
            }
            assert failed_trace.status == WorkflowNodeExecutionStatus.FAILED
            assert failed_trace.error == "User requested stop"
            assert failed_trace.execution_metadata == {
                "agent_log": {
                    "invocation_id": "inv-2",
                    "external_task_id": "task-073",
                    "cancellation_state": "unconfirmed",
                    "cancel_request_sent": True,
                }
            }
            assert retry_trace.execution_metadata is None

        @pytest.mark.parametrize("tool_traces", [False, True])
        def test_trace_assembly_uses_a_session_from_the_injected_factory(
            self,
            service_dependencies: tuple[MagicMock, MagicMock],
            monkeypatch: pytest.MonkeyPatch,
            tool_traces: bool,
        ) -> None:
            node_executions, workflow_runs = service_dependencies
            workflow_runs.get_workflow_run_by_id.return_value = _workflow_run()
            service = WorkflowRunService(
                source_access=lambda *_: AdmissionDecision.ALLOWED,
                app_web_url="",
                queries=WorkflowRunHistory(
                    workflow_runs=workflow_runs,
                    node_executions=node_executions,
                    session_factory=sessionmaker(class_=_CloseTrackingSession),
                ),
            )
            expected_executions = (
                node_executions.get_workflow_tool_executions.return_value
                if tool_traces
                else node_executions.get_executions_by_workflow_run.return_value
            )
            assembly_sessions: list[Session] = []

            def assemble(
                executions: object, repository: object, *, session: Session
            ) -> list[WorkflowNodeExecutionTrace]:
                assert executions is expected_executions
                assert repository is node_executions
                assembly_sessions.append(session)
                return []

            monkeypatch.setattr(service_module, "assemble_workflow_node_execution_traces", assemble)
            context = _request_context()

            if tool_traces:
                service.get_workflow_tool_node_executions(
                    context, app_id="app-1", run_id="run-1", node_execution_id="parent-1"
                )
            else:
                service.get_workflow_run_node_executions(context, app_id="app-1", run_id="run-1")

            [assembly_session] = assembly_sessions
            assert isinstance(assembly_session, _CloseTrackingSession)
            assert assembly_session.closed


@pytest.fixture
def workflow_runs() -> DifyAPISQLAlchemyWorkflowRunRepository:
    return DifyAPISQLAlchemyWorkflowRunRepository(sessionmaker())


def _service(workflow_runs: DifyAPISQLAlchemyWorkflowRunRepository) -> WorkflowRunService:
    return WorkflowRunService(
        source_access=lambda *_: AdmissionDecision.ALLOWED,
        app_web_url="https://web.example.com/",
        queries=WorkflowRunHistory(
            workflow_runs=workflow_runs,
            node_executions=DifyAPISQLAlchemyWorkflowNodeExecutionRepository(sessionmaker()),
            session_factory=sessionmaker(),
        ),
    )


def _request_context(*, workspace_id: str = "tenant-1") -> RequestContext:
    return RequestContext(
        request_id="request-1",
        trace_id="trace-1",
        account_id="account-1",
        active_workspace_id=workspace_id,
    )


def test_get_pause_details_returns_none_when_run_is_not_found(
    workflow_runs: DifyAPISQLAlchemyWorkflowRunRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    lookups: list[tuple[str, str]] = []

    def missing(_session: Session, *, workspace_id: str, workflow_run_id: str) -> None:
        lookups.append((workspace_id, workflow_run_id))

    monkeypatch.setattr(workflow_runs, "get_pause_record", missing)

    result = _service(workflow_runs).get_pause_details(_request_context(), workflow_run_id="run-1")

    assert result is None
    assert lookups == [("tenant-1", "run-1")]


@pytest.mark.parametrize("status", [WorkflowExecutionStatus.SUCCEEDED, WorkflowExecutionStatus.PAUSED])
def test_get_pause_details_returns_empty_details_without_an_active_pause(
    workflow_runs: DifyAPISQLAlchemyWorkflowRunRepository,
    status: WorkflowExecutionStatus,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = WorkflowRunPauseRecord(
        status=status,
        pause=None,
    )
    monkeypatch.setattr(workflow_runs, "get_pause_record", lambda *_args, **_kwargs: record)

    result = _service(workflow_runs).get_pause_details(_request_context(), workflow_run_id="run-1")

    assert result == WorkflowRunPauseDetails(paused_at=None, paused_nodes=())


def test_get_pause_details_maps_human_input_and_token(
    workflow_runs: DifyAPISQLAlchemyWorkflowRunRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    reason = HumanInputRequired(
        form_id="form-1",
        form_content="Approve?",
        node_id="node-1",
        node_title="Approval",
    )
    paused_at = datetime(2026, 1, 2, 3, 4, 5)
    pause_model = WorkflowPause(workflow_id="workflow-1", workflow_run_id="run-1", state_object_key="state")
    pause_model.created_at = paused_at
    pause = _PrivateWorkflowPauseEntity(pause_model=pause_model)
    record = WorkflowRunPauseRecord(
        status=WorkflowExecutionStatus.PAUSED,
        pause=pause,
    )

    lookups: list[tuple[str, str]] = []

    def pause_record(_session: Session, *, workspace_id: str, workflow_run_id: str) -> WorkflowRunPauseRecord:
        lookups.append((workspace_id, workflow_run_id))
        return record

    monkeypatch.setattr(workflow_runs, "get_pause_record", pause_record)
    monkeypatch.setattr(workflow_runs, "get_legacy_form_tokens", lambda *_args, **_kwargs: {"form-1": "form-token"})
    monkeypatch.setattr(
        "adapters.workflow.run_history.load_workflow_pause_snapshot",
        lambda *_args, **_kwargs: WorkflowPauseSnapshot(
            runtime_state=RuntimeState(workflow_id="workflow", variable_pool=VariablePool(), start_at=0),
            reasons=(reason,),
            v2_forms={},
        ),
    )

    result = _service(workflow_runs).get_pause_details(
        _request_context(workspace_id="tenant-context"),
        workflow_run_id="run-1",
    )

    assert result == WorkflowRunPauseDetails(
        paused_at=paused_at,
        paused_nodes=(
            WorkflowRunPausedNode(
                node_id="node-1",
                node_title="Approval",
                form_id="form-1",
                form_version="1",
                form_token="form-token",
                backstage_input_url="https://web.example.com/form/form-token",
            ),
        ),
    )

    assert lookups == [("tenant-context", "run-1")]


def test_get_pause_details_rejects_unsupported_pause_reason(
    workflow_runs: DifyAPISQLAlchemyWorkflowRunRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = WorkflowRunPauseRecord(
        status=WorkflowExecutionStatus.PAUSED,
        pause=_PrivateWorkflowPauseEntity(
            pause_model=WorkflowPause(workflow_id="workflow-1", workflow_run_id="run-1", state_object_key="state")
        ),
    )
    monkeypatch.setattr(workflow_runs, "get_pause_record", lambda *_args, **_kwargs: record)
    monkeypatch.setattr(
        "adapters.workflow.run_history.load_workflow_pause_snapshot",
        lambda *_args, **_kwargs: WorkflowPauseSnapshot(
            runtime_state=RuntimeState(workflow_id="workflow", variable_pool=VariablePool(), start_at=0),
            reasons=(SchedulingPause(message="Waiting for external input"),),
            v2_forms={},
        ),
    )

    with pytest.raises(NotImplementedError, match="Pause details do not support SchedulingPause"):
        _service(workflow_runs).get_pause_details(_request_context(), workflow_run_id="run-1")


def test_history_cursor_does_not_skip_runs_with_the_same_timestamp(
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    with sqlite_session_factory.begin() as session:
        for index in (1, 2, 3):
            run = _workflow_run(run_id=f"run-{index}")
            run.created_at = datetime(2026, 1, 1)
            session.add(run)
    repository = DifyAPISQLAlchemyWorkflowRunRepository(sqlite_session_factory)
    cursor = None
    for expected in ("run-3", "run-2", "run-1"):
        page = repository.get_paginated_workflow_runs(
            tenant_id="tenant-1",
            app_id="app-1",
            triggered_from=WorkflowRunTriggeredFrom.APP_RUN,
            last_id=cursor,
            limit=1,
        )
        assert [row.id for row in page.data] == [expected]
        assert page.has_more == (expected != "run-1")
        cursor = expected


def test_history_keeps_scoped_creator_graph_and_optional_chat_references(
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    from models.account import Account
    from models.enums import ConversationFromSource, MessageStatus
    from models.model import Message
    from services.workflow.run_queries import WorkflowRunSnapshot

    sessions = sqlite_session_factory
    with sessions.begin() as session:
        account = Account(name="Creator", email="creator@example.com")
        account.id = "account-1"
        session.add(account)
        run = _workflow_run()
        run.graph = '{"nodes":[{"id":"saved"}]}'
        run.inputs = '{"query":"question"}'
        session.add(run)
        message = Message(
            app_id="app-1",
            conversation_id="conversation-1",
            query="test",
            answer="answer",
            status=MessageStatus.NORMAL,
            from_source=ConversationFromSource.API,
        )
        message.id = "message-1"
        message.workflow_run_id = run.id
        session.add(message)
        other = _workflow_run(run_id="run-2")
        other.app_id = "other-app"
        session.add(other)
    queries = WorkflowRunHistory(
        workflow_runs=DifyAPISQLAlchemyWorkflowRunRepository(sessions),
        node_executions=DifyAPISQLAlchemyWorkflowNodeExecutionRepository(sessions),
        session_factory=sessions,
    )
    service = WorkflowRunService(queries=queries, app_web_url="", source_access=lambda *_: AdmissionDecision.ALLOWED)
    context = _request_context()
    record = service.get_workflow_run(context, app_id="app-1", run_id="run-1")
    assert isinstance(record, WorkflowRunSnapshot)
    assert record.created_by == "account-1"
    assert record.type == "chat"
    assert record.created_by_account == {"id": "account-1", "email": "creator@example.com", "name": "Creator"}
    assert record.inputs_dict == {"query": "question"}
    assert record.graph_dict == {"nodes": [{"id": "saved"}]}
    assert service.get_workflow_run(context, app_id="other-app", run_id="run-1") is None
    assert service.get_workflow_run(_request_context(workspace_id="other"), app_id="app-1", run_id="run-1") is None
    assert service.get_workflow_run_node_executions(context, app_id="app-1", run_id="run-2") == []
    assert queries.replay_nodes(record) == []
    assert service.get_paginate_workflow_runs(context, app_id="app-1", args={}).data == ()
    page = service.get_paginate_advanced_chat_workflow_runs(
        context,
        app_id="app-1",
        args={"limit": 1, "status": "succeeded"},
        triggered_from=WorkflowRunTriggeredFrom.APP_RUN,
    )
    assert page.limit == 1
    assert not page.has_more
    assert [(row.id, row.message_id, row.conversation_id) for row in page.data] == [
        ("run-1", "message-1", "conversation-1")
    ]
    assert page.data[0].created_by_account == record.created_by_account
    with pytest.raises(ValueError, match="Last workflow run not exists"):
        service.get_paginate_workflow_runs(
            context, app_id="app-1", args={"last_id": "run-2"}, triggered_from=WorkflowRunTriggeredFrom.APP_RUN
        )


@pytest.mark.parametrize("role", [CreatorUserRole.END_USER, CreatorUserRole.DATASET_API_KEY])
def test_detail_uses_stored_creator_role_before_resolving_an_end_user(
    sqlite_session_factory: sessionmaker[Session], role: CreatorUserRole
) -> None:
    from machinery.context import AppRequestContext
    from models.enums import EndUserType
    from models.model import EndUser

    sessions = sqlite_session_factory
    with sessions.begin() as session:
        end_user = EndUser(tenant_id="tenant-1", app_id="app-1", type=EndUserType.SERVICE_API, session_id="original")
        run = _workflow_run()
        run.created_by_role = role
        run.created_by = end_user.id
        session.add_all([run, end_user])

    queries = WorkflowRunHistory(
        workflow_runs=DifyAPISQLAlchemyWorkflowRunRepository(sessions),
        node_executions=DifyAPISQLAlchemyWorkflowNodeExecutionRepository(sessions),
        session_factory=sessions,
    )
    record = queries.detail(AppRequestContext(tenant_id="tenant-1", app_id="app-1"), "run-1")
    assert record is not None
    assert record.created_by_role == role
    assert record.created_by_account is None
    if role == CreatorUserRole.END_USER:
        assert record.created_by_end_user is not None
        assert record.created_by_end_user["session_id"] == "original"
    else:
        assert record.created_by_end_user is None


@pytest.mark.parametrize(("tenant_id", "app_id"), [("foreign", "app-1"), ("tenant-1", "foreign")])
def test_event_and_detail_cannot_resolve_a_creator_outside_the_run(
    sqlite_session_factory: sessionmaker[Session], tenant_id: str, app_id: str
) -> None:
    from machinery.context import AppRequestContext
    from models.enums import EndUserType
    from models.model import EndUser

    with sqlite_session_factory.begin() as session:
        actor = EndUser(tenant_id=tenant_id, app_id=app_id, type=EndUserType.SERVICE_API, session_id="hidden")
        run = _workflow_run()
        run.created_by_role = CreatorUserRole.END_USER
        run.created_by = actor.id
        session.add_all([actor, run])
    reader = WorkflowRunHistory(
        workflow_runs=DifyAPISQLAlchemyWorkflowRunRepository(sqlite_session_factory),
        node_executions=DifyAPISQLAlchemyWorkflowNodeExecutionRepository(sqlite_session_factory),
        session_factory=sqlite_session_factory,
    )
    result = reader.detail(AppRequestContext(tenant_id="tenant-1", app_id="app-1"), "run-1")
    assert result is not None
    assert result.created_by_end_user is None
    assert reader.event_creator(result) == {"id": result.created_by}


def test_failed_trace_keeps_the_callers_provider_cache(
    sqlite_session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    import contexts
    from machinery.context import AppRequestContext

    reader = WorkflowRunHistory(
        workflow_runs=DifyAPISQLAlchemyWorkflowRunRepository(sqlite_session_factory),
        node_executions=DifyAPISQLAlchemyWorkflowNodeExecutionRepository(sqlite_session_factory),
        session_factory=sqlite_session_factory,
    )
    previous = contexts.plugin_tool_providers.get({})
    contexts.plugin_tool_providers.set(previous)

    def fail(*_args: object, **_kwargs: object) -> None:
        assert contexts.plugin_tool_providers.get() is not previous
        raise ValueError("cannot decode retry history")

    monkeypatch.setattr(service_module, "assemble_workflow_node_execution_traces", fail)
    with pytest.raises(ValueError, match="cannot decode retry history"):
        reader.traces(AppRequestContext(tenant_id="tenant-1", app_id="app-1"), "run-1", parent_id=None)
    assert contexts.plugin_tool_providers.get() is previous
