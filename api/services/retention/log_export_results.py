"""Authorize recovery, dismissal and retry of requester-owned export results."""

from collections.abc import Generator, Mapping
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from domain.rbac.permissions import RBACPermission, RBACResourceScope, ResourceIdentity, app_target
from enums.account import TenantAccountRole
from machinery.context import RequestContext
from services.agent.observability_contracts import AgentObservabilityNotFoundError
from services.entities.conversation_entities import ConsoleConversationScope
from services.errors.app import ConsoleAppNotFoundError
from services.errors.base import NoPermissionError
from services.rbac.admission import RBACAdmission
from services.rbac.contracts import AdmissionDecision, LocatedCheck
from services.rbac.resource_queries import ResourceQueryService
from services.retention.log_export_access import LogExportAccess
from services.retention.log_export_task import (
    AgentLogExportTask,
    ConversationLogExportTask,
    LogExportKind,
    LogExportResult,
    LogExportResults,
    WorkflowLogExportTask,
)
from services.workflow_app_log_contracts import WorkflowLogScope


class InvalidLogExportKindError(Exception):
    """A result URL specifies an unknown export kind."""


class LogExportTargetDeniedError(Exception):
    """The resource permission was denied."""


class LogExportTargetMissingError(Exception):
    """No applicable resource exists for the declared permission."""


type RetriedTask = AgentLogExportTask | ConversationLogExportTask | WorkflowLogExportTask


class RetryExport(Protocol):
    def retry_task(self, *, tenant_id: str, app_id: str, requested_by: str, task_id: str) -> RetriedTask: ...


class ResolveExportTarget(Protocol):
    def __call__(
        self, context: RequestContext, target_id: str, /
    ) -> ConsoleConversationScope | WorkflowLogScope | str: ...


@dataclass(frozen=True, slots=True)
class ExportTarget:
    """Pair each kind's existing scope query with its typed retry service."""

    resolve: ResolveExportTarget
    tasks: RetryExport


@dataclass(frozen=True, slots=True)
class VisibleLogExportPage:
    """The candidate cursor and activity flag remain requester-scoped even when every target is hidden."""

    results: tuple[tuple[LogExportResult, str], ...] = ()
    has_active: bool = False
    next_offset: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class LogExportResultService:
    """Never disclose a saved result or mutate it without current access to the underlying target."""

    index: LogExportResults
    access: LogExportAccess
    admission: RBACAdmission
    resources: ResourceQueryService
    targets: Mapping[LogExportKind, ExportTarget]

    def _checks(self, tenant_id: str, kind: LogExportKind, target_id: str) -> Generator[LocatedCheck]:
        """Resolve the same Agent or plain App as the direct routes only when RBAC is enabled."""
        if kind is LogExportKind.AGENT:
            yield LocatedCheck(
                RBACPermission.AGENT_LOG_MANAGE,
                ResourceIdentity(RBACResourceScope.AGENT, target_id),
                lambda tenant, identity: self.resources.get_agent_creator(tenant, identity.id),
            )
        else:
            binding = self.resources.get_app_agent_binding(tenant_id, target_id)
            yield LocatedCheck(
                RBACPermission.APP_LOG_AND_ANNOTATION,
                app_target(target_id, binding, RBACResourceScope.APP),
                lambda tenant, identity: self.resources.get_app_maintainer(tenant, identity.id),
            )

    def _target_name(self, context: RequestContext, kind: LogExportKind, target_id: str) -> str:
        """Authorize the resource before resolving a current name, including when RBAC is disabled."""
        tenant_id = context.active_workspace_id
        decision = self.admission.decide(tenant_id, context.account_id, self._checks(tenant_id, kind, target_id))
        if decision is AdmissionDecision.NO_TARGET:
            raise LogExportTargetMissingError
        if decision is AdmissionDecision.FORBIDDEN:
            raise LogExportTargetDeniedError
        target = self.targets[kind].resolve(context, target_id)
        if isinstance(target, str):
            return target
        if target.app_name is None:
            raise LogExportTargetMissingError
        return target.app_name

    def _result_name(self, context: RequestContext, result: LogExportResult) -> str:
        """Reject malformed saved target IDs without swallowing errors from the live authorization check."""
        try:
            target_id = str(UUID(result.app_id))
        except ValueError as error:
            raise LogExportTargetMissingError from error
        return self._target_name(context, result.kind, target_id)

    def list_page(self, context: RequestContext, role: TenantAccountRole | None, offset: int) -> VisibleLogExportPage:
        """Read one account's candidates, skip billing on empty pages, and authorize each distinct target once."""
        if not TenantAccountRole.is_privileged_role(role):
            return VisibleLogExportPage()
        page = self.index.list_page(
            tenant_id=context.active_workspace_id, requested_by=context.account_id, offset=offset
        )
        if not (page.has_active or page.results or page.next_offset is not None):
            return VisibleLogExportPage()
        if not self.access.entitled(context.active_workspace_id):
            return VisibleLogExportPage()

        names: dict[tuple[LogExportKind, str], str | None] = {}
        visible: list[tuple[LogExportResult, str]] = []
        for result in page.results:
            key = (result.kind, result.app_id)
            if key not in names:
                try:
                    names[key] = self._result_name(context, result)
                except (
                    ConsoleAppNotFoundError,
                    AgentObservabilityNotFoundError,
                    NoPermissionError,
                    LogExportTargetDeniedError,
                    LogExportTargetMissingError,
                ):
                    names[key] = None
            if (name := names[key]) is not None:
                visible.append((result, name))
        return VisibleLogExportPage(tuple(visible), page.has_active, page.next_offset)

    def _admit(
        self, context: RequestContext, role: TenantAccountRole | None, export_kind: str, target_id: str
    ) -> LogExportKind:
        """Authorize role and plan before parsing the kind, then recheck target access before any mutation."""
        self.access.require_access(context, role)
        try:
            kind = LogExportKind(export_kind)
        except ValueError as exc:
            raise InvalidLogExportKindError from exc
        self._target_name(context, kind, target_id)
        return kind

    def dismiss(
        self, context: RequestContext, role: TenantAccountRole | None, export_kind: str, target_id: str, task_id: str
    ) -> None:
        """Consume only this requester's notification after active resource admission."""
        kind = self._admit(context, role, export_kind, target_id)
        self.index.dismiss(
            tenant_id=context.active_workspace_id,
            requested_by=context.account_id,
            kind=kind,
            app_id=target_id,
            task_id=task_id,
        )

    def retry(
        self, context: RequestContext, role: TenantAccountRole | None, export_kind: str, target_id: str, task_id: str
    ) -> RetriedTask:
        """After current access checks, retry only the requester's failed task with its persisted filters."""
        kind = self._admit(context, role, export_kind, target_id)
        return self.targets[kind].tasks.retry_task(
            tenant_id=context.active_workspace_id, requested_by=context.account_id, app_id=target_id, task_id=task_id
        )
