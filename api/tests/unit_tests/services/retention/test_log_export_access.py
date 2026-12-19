"""Export authorization preserves the active workspace and the requester's private preferences."""

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from enums.account import TenantAccountRole
from enums.app import AppMode
from extensions.ext_application_services import ApplicationServices
from machinery.context import RequestContext
from services.agent.observability_contracts import AgentObservabilityNotFoundError
from services.errors.app import ConsoleAppNotFoundError
from services.retention.log_export_access import (
    LogExportAccess,
    LogExportForbiddenError,
    LogExportPlanRequiredError,
    download_workspace,
)
from services.retention.log_export_preferences import (
    LogExportEmailState,
    LogExportMailUnavailableError,
    LogExportPreferences,
)
from services.retention.log_export_results import ExportTarget, InvalidLogExportKindError
from services.retention.log_export_task import (
    LogExportKind,
    LogExportResult,
    LogExportResultPage,
    LogExportStatus,
    LogExportTaskNotFoundError,
    WorkflowLogExportTask,
)
from services.workflow_app_log_contracts import WorkflowLogExportFilters, WorkflowLogScope
from services.workspace.contracts import WorkspaceSnapshot
from tests.helpers.unit.model_factories import make_app

CONTEXT = RequestContext("request", None, "account", "active")
OWNER = TenantAccountRole.OWNER
NOW = datetime(2026, 5, 3, tzinfo=UTC)


@pytest.mark.parametrize(
    ("workspace", "role", "status"),
    [
        ("other", "owner", "normal"),
        ("target", "owner", "archive"),
        ("target", "unknown", "normal"),
        ("target", None, "normal"),
    ],
)
def test_invalid_download_membership_fails_before_rbac(workspace: str, role: str | None, status: str) -> None:
    membership = WorkspaceSnapshot(id=workspace, name="Workspace", role=role, status=status, created_at=NOW)
    with pytest.raises(LogExportForbiddenError):
        download_workspace(CONTEXT, "target", lambda *_: membership)
    assert CONTEXT.active_workspace_id == "active"


def test_download_role_is_evaluated_in_requested_workspace_only() -> None:
    def membership(account_id: str, workspace_id: str) -> WorkspaceSnapshot:
        assert (account_id, workspace_id) == ("account", "target")
        return WorkspaceSnapshot(id=workspace_id, name="Workspace", role="editor", status="normal", created_at=NOW)

    target, role = download_workspace(CONTEXT, "target", membership)
    assert target == CONTEXT._replace(active_workspace_id="target")
    assert role is TenantAccountRole.EDITOR
    with pytest.raises(LogExportForbiddenError):
        LogExportAccess(lambda _: pytest.fail("editor must not reach billing")).require_access(target, role)


@dataclass
class _Results:
    page: LogExportResultPage
    reads: list[tuple[str, str, int]] = field(default_factory=list)

    def list_page(self, *, tenant_id: str, requested_by: str, offset: int) -> LogExportResultPage:
        self.reads.append((tenant_id, requested_by, offset))
        return self.page

    def dismiss(self, *, tenant_id: str, requested_by: str, kind: LogExportKind, app_id: str, task_id: str) -> None:
        pytest.fail(f"unexpected dismissal: {tenant_id}, {requested_by}, {kind}, {app_id}, {task_id}")


def test_result_recovery_caches_both_hidden_and_visible_targets_by_kind(
    account_application_services: ApplicationServices,
) -> None:
    service = account_application_services.log_export_results
    target = str(uuid4())
    workflow = LogExportResult(LogExportKind.WORKFLOW, target, "first", LogExportStatus.READY, NOW, None, None)
    hidden = replace(workflow, kind=LogExportKind.AGENT, task_id="hidden")
    second = replace(workflow, task_id="second")
    malformed = replace(workflow, app_id="invalid", task_id="stale")
    index = _Results(LogExportResultPage((hidden, malformed, workflow, second, hidden), True, 16))
    reads: list[LogExportKind] = []

    def resolve_workflow(context: RequestContext, app_id: str) -> WorkflowLogScope:
        assert context == CONTEXT
        assert app_id == target
        reads.append(LogExportKind.WORKFLOW)
        return WorkflowLogScope(tenant_id="active", app_id=app_id, app_name="Workflow")

    def resolve_agent(context: RequestContext, agent_id: str) -> str:
        assert context == CONTEXT
        assert agent_id == target
        reads.append(LogExportKind.AGENT)
        raise AgentObservabilityNotFoundError

    service = replace(
        service,
        index=index,
        targets={
            LogExportKind.WORKFLOW: ExportTarget(resolve_workflow, account_application_services.workflow_log_exports),
            LogExportKind.AGENT: ExportTarget(resolve_agent, account_application_services.agent_log_exports),
        },
    )
    page = service.list_page(CONTEXT, OWNER, 12)
    assert index.reads == [("active", "account", 12)]
    assert reads == [LogExportKind.AGENT, LogExportKind.WORKFLOW]
    assert page.results == ((workflow, "Workflow"), (second, "Workflow"))
    assert page.has_active
    assert page.next_offset == 16


def test_saved_workflow_result_is_hidden_after_a_mode_change(
    account_application_services: ApplicationServices, sqlite_session: Session
) -> None:
    app_id = str(uuid4())
    app = make_app(app_id=app_id, tenant_id=CONTEXT.active_workspace_id, mode=AppMode.WORKFLOW, name="Approval")
    sqlite_session.add(app)
    sqlite_session.commit()
    task = LogExportResult(LogExportKind.WORKFLOW, app_id, "task", LogExportStatus.READY, NOW, None, None)
    index = _Results(LogExportResultPage((task,), False, None))
    service = replace(account_application_services.log_export_results, index=index)
    assert service.list_page(CONTEXT, OWNER, 0).results == ((task, "Approval"),)
    app.mode = AppMode.ADVANCED_CHAT
    sqlite_session.commit()
    assert service.list_page(CONTEXT, OWNER, 0).results == ()
    with pytest.raises(ConsoleAppNotFoundError, match=r"^Workflow app not found\.$"):
        service.dismiss(CONTEXT, OWNER, LogExportKind.WORKFLOW.value, app_id, "task")


def test_result_access_short_circuits_before_kind_and_billing(
    account_application_services: ApplicationServices,
) -> None:
    calls: list[str] = []

    def unpaid(tenant: str) -> bool:
        calls.append(tenant)
        return False

    index = _Results(LogExportResultPage((), False, None))
    service = replace(account_application_services.log_export_results, index=index, access=LogExportAccess(unpaid))
    assert not service.list_page(CONTEXT, TenantAccountRole.EDITOR, 0).results
    assert not index.reads
    assert not service.list_page(CONTEXT, OWNER, 0).results
    with pytest.raises(LogExportForbiddenError):
        service.dismiss(CONTEXT, TenantAccountRole.EDITOR, "unknown", "target", "task")
    assert not calls
    with pytest.raises(LogExportPlanRequiredError):
        service.retry(CONTEXT, OWNER, "unknown", "target", "task")
    assert calls == ["active"]
    with pytest.raises(InvalidLogExportKindError):
        replace(service, access=LogExportAccess(lambda _: True)).dismiss(CONTEXT, OWNER, "unknown", "target", "task")


def test_preferences_hide_foreign_and_terminal_tasks_before_mail_lookup() -> None:
    task = WorkflowLogExportTask.pending(
        tenant_id="active", app_id="app", requested_by="account", filters=WorkflowLogExportFilters()
    )
    kind = LogExportKind.WORKFLOW
    preferences = LogExportPreferences(
        store=_MailStore(),
        available=lambda: pytest.fail("private or terminal tasks must not check mail availability"),
    )
    assert preferences.read(task, "other", kind) is None
    with pytest.raises(LogExportTaskNotFoundError):
        preferences.update(task, "other", kind, enabled=True)
    for status in (LogExportStatus.CANCELED, LogExportStatus.FAILED):
        assert preferences.read(task.model_copy(update={"status": status}), "account", kind) is None
    unavailable = replace(preferences, available=lambda: False)
    assert unavailable.read(task, "account", kind) is None
    with pytest.raises(LogExportMailUnavailableError):
        unavailable.update(task, "account", kind, enabled=True)


@dataclass
class _MailStore:
    state: LogExportEmailState = LogExportEmailState.OFF

    def get_state(
        self, *, tenant_id: str, app_id: str, task_id: str, export_kind: LogExportKind
    ) -> LogExportEmailState:
        assert (tenant_id, app_id, task_id, export_kind) == ("active", "workflow", "saved", LogExportKind.WORKFLOW)
        return self.state

    def set_enabled(
        self, *, tenant_id: str, app_id: str, task_id: str, export_kind: LogExportKind, requested_by: str, enabled: bool
    ) -> LogExportEmailState:
        assert (tenant_id, app_id, task_id, export_kind) == ("active", "workflow", "saved", LogExportKind.WORKFLOW)
        assert requested_by == "account"
        self.state = LogExportEmailState.WAITING if enabled else LogExportEmailState.OFF
        return self.state


def test_requester_reads_and_updates_the_same_scoped_preference() -> None:
    task = WorkflowLogExportTask(
        tenant_id="active",
        app_id="workflow",
        requested_by="account",
        task_id="saved",
        filters=WorkflowLogExportFilters(),
        created_at=NOW,
        expires_at=None,
    )
    preferences = LogExportPreferences(store=_MailStore(), available=lambda: True)
    kind = LogExportKind.WORKFLOW
    assert preferences.read(task, "account", kind) is LogExportEmailState.OFF
    assert preferences.update(task, "account", kind, enabled=True) is LogExportEmailState.WAITING
    assert preferences.read(task, "account", kind) is LogExportEmailState.WAITING
    assert preferences.update(task, "account", kind, enabled=False) is LogExportEmailState.OFF
