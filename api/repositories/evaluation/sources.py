"""Short, workspace-scoped reads used before running or inspecting evaluations."""

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from machinery.context import RequestContext
from models.account import Account, TenantAccountJoin
from models.agent import Agent
from models.dataset import Dataset
from models.evaluation import EvaluationConfiguration, EvaluationRun, EvaluationTargetType
from models.model import App, UploadFile
from models.snippet import CustomizedSnippet
from models.workflow import Workflow, WorkflowKind, WorkflowType
from repositories.agent.agent_app_queries import active_app_backed_agent_filter
from repositories.app.console_repository import find_console_app
from services.errors.evaluation import EvaluationNotFoundError
from services.evaluation.console import EvaluationTarget, EvaluationUpload, TargetKind


def require_target(session: Session, target: EvaluationTarget) -> App | Agent | CustomizedSnippet:
    """Rebind a visible target inside a template or node query without retaining the admission session."""
    row: App | Agent | CustomizedSnippet | None
    if target.kind == TargetKind.APPS:
        row = find_console_app(session, workspace_id=target.workspace_id, app_id=target.id)
    elif target.kind == TargetKind.SNIPPETS:
        row = session.scalar(
            select(CustomizedSnippet).where(
                CustomizedSnippet.id == target.id, CustomizedSnippet.tenant_id == target.workspace_id
            )
        )
    else:
        row = session.scalar(
            select(Agent).where(
                Agent.id == target.id, active_app_backed_agent_filter(target.workspace_id), Agent.app_id.is_not(None)
            )
        )
    if row is None:
        raise EvaluationNotFoundError("Evaluation target not found.")
    return row


def workflow_app_names(session: Session, tenant_id: str, app_ids: set[str]) -> dict[str, str]:
    """Look up only names in the evaluator's workspace, ignoring stale references."""
    if not app_ids:
        return {}
    return {
        row.id: row.name
        for row in session.execute(select(App.id, App.name).where(App.tenant_id == tenant_id, App.id.in_(app_ids)))
    }


class EvaluationSources:
    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._sessions = session_factory

    def exists(self, target: EvaluationTarget) -> bool:
        """Check the workspace and roster binding before allowing the request body to be parsed."""
        with self._sessions() as session:
            try:
                require_target(session, target)
            except EvaluationNotFoundError:
                return False
            return True

    def upload(self, workspace_id: str, file_id: str) -> EvaluationUpload | None:
        """Only expose the storage key and name for an upload in this workspace."""
        with self._sessions() as session:
            row = session.execute(
                select(UploadFile.key, UploadFile.name).where(
                    UploadFile.id == file_id, UploadFile.tenant_id == workspace_id
                )
            ).one_or_none()
            return EvaluationUpload(row.key, row.name) if row is not None else None

    def retry_file(self, target: EvaluationTarget, run_id: str) -> str | None:
        """Distinguish an inaccessible run from an owned run with no file, then close the session."""
        with self._sessions() as session:
            row = session.execute(
                select(EvaluationRun.dataset_file_id).where(
                    EvaluationRun.id == run_id,
                    EvaluationRun.tenant_id == target.workspace_id,
                    EvaluationRun.target_type == target.kind.value,
                    EvaluationRun.target_id == target.id,
                )
            ).one_or_none()
            if row is None:
                raise EvaluationNotFoundError("Evaluation run not found.")
            return row.dataset_file_id

    def associated_targets(self, context: RequestContext, workflow_id: str) -> list[dict[str, str]] | None:
        """The route's workflow ID denotes an evaluator app, whose published version must still exist."""
        tenant_id = context.active_workspace_id
        with self._sessions() as session:
            workflow = session.scalar(
                select(Workflow)
                .join(App, App.workflow_id == Workflow.id)
                .where(
                    App.tenant_id == tenant_id,
                    App.id == workflow_id,
                    App.status == "normal",
                    Workflow.tenant_id == tenant_id,
                    Workflow.app_id == App.id,
                )
            )
            if (
                workflow is None
                or workflow.type != WorkflowType.WORKFLOW
                or workflow.resolved_kind != WorkflowKind.EVALUATION
            ):
                return None
            targets = session.execute(
                select(EvaluationConfiguration.target_type, EvaluationConfiguration.target_id).where(
                    EvaluationConfiguration.tenant_id == tenant_id,
                    EvaluationConfiguration.evaluator_app_id == workflow_id,
                )
            ).all()
            ids: dict[EvaluationTargetType, set[str]] = {}
            for kind, resource_id in targets:
                ids.setdefault(kind, set()).add(resource_id)
            names = {
                EvaluationTargetType.APPS: workflow_app_names(
                    session, tenant_id, ids.get(EvaluationTargetType.APPS, set())
                )
            }
            for kind, model in (
                (EvaluationTargetType.SNIPPETS, CustomizedSnippet),
                (EvaluationTargetType.KNOWLEDGE_BASE, Dataset),
            ):
                if kind in ids:
                    names[kind] = {
                        row.id: row.name
                        for row in session.execute(
                            select(model.id, model.name).where(model.tenant_id == tenant_id, model.id.in_(ids[kind]))
                        )
                    }
            return [
                {
                    "target_type": kind.value,
                    "target_id": resource_id,
                    "target_name": names.get(kind, {}).get(resource_id, ""),
                }
                for kind, resource_id in targets
            ]


def _service_account(session: Session, *, tenant_id: str, creator_id: str | None, kind: str, target_id: str) -> Account:
    """Bind an existing creator to the target workspace only after confirming their membership."""
    if not creator_id:
        raise ValueError(f"{kind} with id {target_id} has no creator")
    account = session.scalar(select(Account).where(Account.id == creator_id))
    if account is None:
        raise ValueError(f"Creator account not found for {kind.lower()} {target_id}")
    membership = session.scalar(
        select(TenantAccountJoin.id).where(
            TenantAccountJoin.account_id == account.id, TenantAccountJoin.tenant_id == tenant_id
        )
    )
    if membership is None:
        raise ValueError(f"Creator account {account.id} is not a member of tenant {tenant_id}")
    account.set_tenant_id_with_session(tenant_id, session=session)
    return account


def get_service_account_for_app(session: Session, app_id: str, tenant_id: str) -> Account:
    """Resolve the creator in the caller's execution transaction or reject a missing workspace app."""
    row = session.execute(select(App.created_by).where(App.id == app_id, App.tenant_id == tenant_id)).one_or_none()
    if row is None:
        raise ValueError(f"App with id {app_id} not found")
    return _service_account(session, tenant_id=tenant_id, creator_id=row.created_by, kind="App", target_id=app_id)


def get_service_account_for_snippet(session: Session, snippet_id: str, tenant_id: str) -> Account:
    """Resolve the creator in the caller's execution transaction or reject a missing workspace snippet."""
    row = session.execute(
        select(CustomizedSnippet.created_by).where(
            CustomizedSnippet.id == snippet_id, CustomizedSnippet.tenant_id == tenant_id
        )
    ).one_or_none()
    if row is None:
        raise ValueError(f"Snippet with id {snippet_id} not found")
    return _service_account(
        session, tenant_id=tenant_id, creator_id=row.created_by, kind="Snippet", target_id=snippet_id
    )
