"""Assemble Builder session services with per-application runtime and storage adapters."""

import dataclasses
from collections.abc import Callable
from contextlib import AbstractContextManager
from functools import partial

from sqlalchemy.orm import Session, sessionmaker

from adapters.dify_builder import (
    builder_policy_enabled,
    require_builder_feature,
    require_idle_request_session,
    subscribe_to_session,
)
from configs import dify_config
from domain.dify_builder.models import Action, Actor
from extensions.application_services.dify_builder_cognition_policy import select_cognition_config
from extensions.ext_application_services import application_services
from repositories.credentials.query_repository import CredentialQueryRepository
from services.dify_builder import app_naming, progress_bus, progress_snapshot, session_lock
from services.dify_builder.agent.ping import ping_model
from services.dify_builder.application.access import AppAccess, authorize_app
from services.dify_builder.application.cognition_policy import CognitionPolicyService, select_config
from services.dify_builder.attachment_intake import BuilderAttachmentIntake, MaterialRepository, extract_upload
from services.dify_builder.cognition_model_gateway import NativeCognitionModels
from services.dify_builder.console import BuilderConsole
from services.dify_builder.dify_port import WorkflowServiceDifyPort
from services.dify_builder.execution_policy_service import check_builder_permissions
from services.dify_builder.knowledge_spaces import search_choices
from services.dify_builder.repository import SqlDifyBuilderRepository
from services.dify_builder.revision import BuilderRevisions
from services.dify_builder.service import DifyBuilderService
from services.rbac.resource_queries import ResourceQueryService
from tasks.dify_builder_advance_task import advance_session


def _enqueue(session_id: str, action: Action, actor: Actor, token: str) -> None:
    advance_session.delay(session_id, dataclasses.asdict(action), dataclasses.asdict(actor), token)


def authorize_builder_app(actor: Actor, app_id: str, access: AppAccess) -> None:
    """Resolve the active application for worker-side live permission checks."""
    application_services().builder.authorize(actor, app_id, access)


def _authorizer(
    repo: SqlDifyBuilderRepository, queries: ResourceQueryService
) -> Callable[[Actor, str, AppAccess], None]:
    def authorize(actor: Actor, app_id: str, access: AppAccess) -> None:
        authorize_app(
            actor,
            app_id,
            access,
            membership=repo.app_membership,
            rbac_enabled=dify_config.RBAC_ENABLED,
            check_permissions=partial(check_builder_permissions, queries=queries),
        )

    return authorize


def build_builder_console(
    sessions: sessionmaker[Session],
    queries: ResourceQueryService,
    stream_scope: Callable[[], AbstractContextManager] | None,
) -> BuilderConsole:
    """Bind the application database and stream context without retaining a request or live model."""
    from services.dify_builder.fix_intent_repository import SqlFixIntentRepository

    repo = SqlDifyBuilderRepository(sessions)
    authorize = _authorizer(repo, queries)
    port = WorkflowServiceDifyPort()
    revisions = BuilderRevisions(port.read_graph)
    native = NativeCognitionModels(CredentialQueryRepository(session_factory=sessions))
    policy = CognitionPolicyService(repo, native, authorize_app=authorize)
    service = DifyBuilderService(
        repo,
        session_lock,
        _enqueue,
        read_task_dsl_fn=port.read_task_dsl,
        writer_lease_seconds=dify_config.DIFY_BUILDER_MAX_ADVANCE_SECONDS,
        subscribe_fn=subscribe_to_session,
        read_progress=progress_snapshot.read,
        publish_change=progress_bus.publish_session_change,
        authorize_app_fn=authorize,
        get_app_revision_fn=revisions.current,
        get_verification_identity_fn=revisions.verification_identity,
        get_app_name_fn=partial(app_naming.current_app_name, sessions=sessions),
        stream_read_scope_fn=stream_scope,
        attachment_intake=build_attachment_intake(repo),
        cognition_policy_fn=partial(
            select_config, require_feature=require_builder_feature, build_policy=lambda: policy
        ),
        fix_intent_repo=SqlFixIntentRepository(repo),
    )
    return BuilderConsole(
        sessions=service,
        policy=policy,
        authorize=authorize,
        policy_enabled=builder_policy_enabled,
        require_feature=require_builder_feature,
        require_idle=require_idle_request_session,
        search_choices=search_choices,
        ping_model=ping_model,
    )


def build_attachment_intake(repo: MaterialRepository) -> BuilderAttachmentIntake:
    """Compose the opt-in local parser over native authorized upload storage."""
    from extensions.ext_storage import storage

    extract = partial(
        extract_upload, load=storage.load_stream, upload_limit=dify_config.UPLOAD_FILE_SIZE_LIMIT * 1024 * 1024
    )
    return BuilderAttachmentIntake(repo, extract)


def build_material_handoff(repo: SqlDifyBuilderRepository) -> DifyBuilderService:
    """Post-release handoff uses the ordinary advance queue, policy and App admission."""
    return DifyBuilderService(
        repo,
        session_lock,
        _enqueue,
        read_task_dsl_fn=WorkflowServiceDifyPort().read_task_dsl,
        writer_lease_seconds=dify_config.DIFY_BUILDER_MAX_ADVANCE_SECONDS,
        authorize_app_fn=authorize_builder_app,
        cognition_policy_fn=select_cognition_config,
        attachment_intake=build_attachment_intake(repo),
    )
