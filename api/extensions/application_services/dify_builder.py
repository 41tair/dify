"""Assemble Builder session services with per-application runtime and storage adapters."""

import dataclasses
from functools import partial

from flask.globals import app_ctx
from sqlalchemy.orm import sessionmaker

from configs import dify_config
from domain.dify_builder.models import Action, Actor
from extensions.application_services.dify_builder_cognition_policy import select_cognition_config
from extensions.ext_application_services import application_services
from extensions.ext_database import db
from services.dify_builder import app_naming, progress_bus, progress_snapshot, session_lock
from services.dify_builder.application.access import AppAccess, authorize_app
from services.dify_builder.attachment_intake import BuilderAttachmentIntake, MaterialRepository, extract_upload
from services.dify_builder.dify_port import WorkflowServiceDifyPort
from services.dify_builder.execution_policy_service import check_builder_permissions
from services.dify_builder.repository import SqlDifyBuilderRepository
from services.dify_builder.revision import executable_graph_revision
from services.dify_builder.service import DifyBuilderService
from tasks.dify_builder_advance_task import advance_session


def _enqueue(session_id: str, action: Action, actor: Actor, token: str) -> None:
    advance_session.delay(session_id, dataclasses.asdict(action), dataclasses.asdict(actor), token)


def authorize_builder_app(actor: Actor, app_id: str, access: AppAccess) -> None:
    """Supply short-lived membership reads and the active app's permission gateway."""
    repo = SqlDifyBuilderRepository(sessionmaker(bind=db.engine, expire_on_commit=False))
    authorize_app(
        actor,
        app_id,
        access,
        membership=repo.app_membership,
        rbac_enabled=dify_config.RBAC_ENABLED,
        check_permissions=lambda member, target, tier: check_builder_permissions(
            member, target, tier, queries=application_services().rbac.queries
        ),
    )


def _get_app_revision(app_id: str, actor: Actor) -> str:
    _graph, revision = WorkflowServiceDifyPort().read_graph(app_id, actor)
    return revision


def _get_verification_identity(app_id: str, actor: Actor) -> tuple[str, str]:
    # read_graph returns both values from one authorized draft in a short session.
    graph, revision = WorkflowServiceDifyPort().read_graph(app_id, actor)
    return revision, executable_graph_revision(graph)


def _get_app_name(app_id: str, actor: Actor) -> str:
    return app_naming.current_app_name(app_id=app_id, tenant_id=actor.tenant_id)


def build_service() -> DifyBuilderService:
    from services.dify_builder.fix_intent_repository import SqlFixIntentRepository

    app = app_ctx.app
    repo = SqlDifyBuilderRepository(sessionmaker(bind=db.engine, expire_on_commit=False))
    return DifyBuilderService(
        repo,
        session_lock,
        _enqueue,
        read_task_dsl_fn=WorkflowServiceDifyPort().read_task_dsl,
        writer_lease_seconds=dify_config.DIFY_BUILDER_MAX_ADVANCE_SECONDS,
        subscribe_fn=progress_bus.subscribe,
        read_progress=progress_snapshot.read,
        publish_change=progress_bus.publish_session_change,
        authorize_app_fn=authorize_builder_app,
        get_app_revision_fn=_get_app_revision,
        get_verification_identity_fn=_get_verification_identity,
        get_app_name_fn=_get_app_name,
        stream_read_scope_fn=app.app_context,
        attachment_intake=build_attachment_intake(repo),
        cognition_policy_fn=select_cognition_config,
        fix_intent_repo=SqlFixIntentRepository(repo),
    )


def build_attachment_intake(repo: MaterialRepository) -> BuilderAttachmentIntake:
    """Compose the opt-in local parser over native authorized upload storage."""
    from extensions.ext_storage import storage

    extract = partial(
        extract_upload, load=storage.load_stream, upload_limit=dify_config.UPLOAD_FILE_SIZE_LIMIT * 1024 * 1024
    )
    return BuilderAttachmentIntake(repo, extract)


def dispatch_pending_builder_material(repo, session_id: str, actor: Actor) -> str:
    """Post-release handoff uses the ordinary advance queue, policy and App admission."""
    intake = build_attachment_intake(repo)
    service = DifyBuilderService(
        repo,
        session_lock,
        _enqueue,
        read_task_dsl_fn=WorkflowServiceDifyPort().read_task_dsl,
        writer_lease_seconds=dify_config.DIFY_BUILDER_MAX_ADVANCE_SECONDS,
        authorize_app_fn=authorize_builder_app,
        cognition_policy_fn=select_cognition_config,
        attachment_intake=intake,
    )
    return service.handoff_material(session_id, actor)
