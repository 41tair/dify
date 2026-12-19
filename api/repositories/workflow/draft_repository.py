"""Tenant-scoped draft reads and atomic workflow writes shared by editor and import paths."""

import json
from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from enums.app import AppMode
from libs.datetime_utils import naive_utc_now
from machinery.context import AppRequestContext
from models import App
from models.workflow import Workflow, WorkflowType
from repositories.app.console_repository import find_console_app
from repositories.workflow.upload_file_references import lock_new_workflow_upload_file_references
from repositories.workflow.version_repository import draft_query, find_draft_workflow
from services.app.console_admission import require_app_mode
from services.errors.app import ConsoleAppNotFoundError
from services.workflow.draft_contracts import DraftChanges
from services.workflow.environment_variable_patch import merge_environment_variable_patch


def draft_exists(session: Session, *, tenant_id: str, app_id: str) -> bool:
    """Return whether this App already has a draft without materializing its graph."""
    return session.execute(select(draft_query(tenant_id=tenant_id, app_id=app_id).exists())).scalar_one()


def lock_draft(session: Session, *, tenant_id: str, app_id: str) -> Workflow | None:
    """Share the caller's transaction and refresh stale state before updating an existing draft."""
    return find_draft_workflow(session, tenant_id=tenant_id, app_id=app_id, for_update=True)


def write_draft(
    *,
    session: Session,
    app: App,
    workflow: Workflow | None,
    account_id: str,
    changes: DraftChanges,
    encrypt_secret: Callable[[str], str] | None,
) -> Workflow:
    """Flush an already validated draft and lock its new upload references without committing the caller's work."""
    previous = (workflow.graph, workflow._conversation_variables) if workflow is not None else ()
    upserts = changes.environment_variable_upserts
    if workflow is None:
        variables = (
            merge_environment_variable_patch(
                changes.environment_variables, upserts, changes.deleted_environment_variable_ids
            )
            if upserts is not None
            else list(changes.environment_variables)
        )
        workflow = Workflow(
            tenant_id=app.tenant_id,
            app_id=app.id,
            type=WorkflowType.from_app_mode(app.mode),
            version=Workflow.VERSION_DRAFT,
            graph=json.dumps(changes.graph),
            _features=json.dumps(changes.features),
            created_by=account_id,
            _conversation_variables=changes.conversation_variables,
        )
        workflow.set_environment_variables(variables, encrypt_secret=encrypt_secret)
        session.add(workflow)
    else:
        workflow.graph = json.dumps(changes.graph)
        workflow.updated_by = account_id
        workflow.updated_at = naive_utc_now()
        # Collaborators can independently change features and variables between graph saves.
        if not changes.graph_only:
            workflow.features = json.dumps(changes.features)
            workflow.conversation_variables = changes.conversation_variables
        if upserts is not None:
            merged = merge_environment_variable_patch(
                workflow.environment_variables,
                upserts,
                changes.deleted_environment_variable_ids,
            )
            workflow.set_environment_variables(merged, encrypt_secret=encrypt_secret)
        elif not changes.graph_only and not changes.preserve_environment_variables:
            workflow.environment_variables = changes.environment_variables

    lock_new_workflow_upload_file_references(
        session,
        tenant_id=app.tenant_id,
        previous_payloads=previous,
        current_payloads=(workflow.graph, workflow._conversation_variables),
    )
    session.flush()
    return workflow


def require_editor_app(session: Session, scope: AppRequestContext, *, for_update: bool = False) -> App:
    """Recheck workspace visibility and mode in the write transaction after any lease wait."""
    app = find_console_app(session, workspace_id=scope.tenant_id, app_id=scope.app_id, for_update=for_update)
    if app is None:
        raise ConsoleAppNotFoundError("App not found.")
    require_app_mode(app.mode, (AppMode.ADVANCED_CHAT, AppMode.WORKFLOW))
    return app
