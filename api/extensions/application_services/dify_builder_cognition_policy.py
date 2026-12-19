"""Compose Builder policy readers and per-invocation runtime adapters."""

from sqlalchemy.orm import sessionmaker

from adapters.dify_builder import require_builder_feature
from domain.dify_builder.models import Actor
from extensions.ext_database import db
from repositories.credentials.query_repository import CredentialQueryRepository
from services.dify_builder.application.cognition_policy import CognitionPolicyService, resolve_invocation, select_config
from services.dify_builder.cognition_model_gateway import (
    ConfiguredInvocation,
    NativeCognitionModels,
    PolicyModelInstance,
    guarded_model,
)
from services.dify_builder.repository import SqlDifyBuilderRepository
from services.dify_builder.task_controls import check_current


def _build_runtime():
    """Bind policy reads and credential resolution to the same short-session factory."""
    from extensions.application_services.dify_builder import authorize_builder_app

    sessions = sessionmaker(bind=db.engine, expire_on_commit=False)
    native = NativeCognitionModels(CredentialQueryRepository(session_factory=sessions))
    policy = CognitionPolicyService(SqlDifyBuilderRepository(sessions), native, authorize_app=authorize_builder_app)
    return policy, native.resolve


def build_cognition_policy_service() -> CognitionPolicyService:
    """Return the workspace policy service without resolving any model."""
    return _build_runtime()[0]


def select_cognition_config(actor: Actor, requested: dict | None) -> dict:
    """Bind the live feature and policy dependencies for session and worker admission."""
    return select_config(
        actor, requested, require_feature=require_builder_feature, build_policy=build_cognition_policy_service
    )


def guarded_cognition_model(
    tenant_id: str, requested: dict | None, *, account_id: str | None, app_id: str | None
) -> PolicyModelInstance:
    """Assemble a proxy that owns no cached admission or provider credentials."""
    from extensions.application_services.dify_builder import authorize_builder_app

    def resolve(actor: Actor) -> ConfiguredInvocation:
        """Bind one checked invocation to the selected model's parameters."""
        instance, parameters = resolve_invocation(
            actor,
            requested,
            app_id=app_id,
            require_feature=require_builder_feature,
            build_runtime=_build_runtime,
            check_current=check_current,
            authorize_app=authorize_builder_app,
        )
        return ConfiguredInvocation(instance, parameters)

    return guarded_model(tenant_id, account_id=account_id, resolve=resolve)
