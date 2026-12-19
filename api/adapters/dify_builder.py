"""Request transaction boundary for Builder operations."""

from collections.abc import Callable

from sqlalchemy.orm import scoped_session

from domain.dify_builder.models import Actor
from extensions.ext_database import db
from services.dify_builder.application.cognition_policy import CognitionPolicyDeniedError
from services.dify_builder.application.commands import SessionSubscription
from services.dify_builder.cognition_model_gateway import ConfiguredInvocation, PolicyModelInstance


def require_idle_request_session() -> None:
    """Refuse a Builder request whose request-scoped session holds a transaction.

    The feature check's billing/enterprise calls and, inside the consent owner
    and dispatch coordinator, external metadata reads, the Redis lease and the
    enqueue must not run under an open request transaction. This guard never
    ends one: a transaction it did not begin may hold another owner's flushed
    or Core writes, which neither a rollback nor a commit may decide here.
    """
    session = db.session() if isinstance(db.session, scoped_session) else db.session
    if session.in_transaction() or session.new or session.dirty or session.deleted:
        raise RuntimeError("real-call request holds an open request-scoped transaction")


def builder_policy_enabled() -> bool:
    """Read the deployment switch without a workspace feature lookup or model probe."""
    from configs import dify_config

    return dify_config.DIFY_BUILDER_ENABLED


def require_builder_feature(actor: Actor) -> None:
    """Reject a disabled workspace before resolving a live model."""
    from services.dify_builder.application.cognition_policy import CognitionPolicyDeniedError
    from services.feature_service import FeatureService

    if not FeatureService.get_features(actor.tenant_id).dify_builder_enabled:
        raise CognitionPolicyDeniedError("feature_unavailable")


def subscribe_to_session(session_id: str) -> SessionSubscription:
    """Check again after feature and App admission, immediately before opening the external subscription."""
    from services.dify_builder import progress_bus

    require_idle_request_session()
    return progress_bus.subscribe(session_id)


def guarded_model(
    tenant_id: str, *, account_id: str | None, resolve: Callable[[Actor], ConfiguredInvocation]
) -> PolicyModelInstance:
    """Capture the app for worker threads. Reject missing identities and re-resolve before each invocation."""
    from flask import current_app

    if not account_id:
        raise CognitionPolicyDeniedError("policy_permission_denied")
    actor = Actor(tenant_id=tenant_id, account_id=account_id)
    app = current_app.app_context().app

    def resolve_in_context() -> ConfiguredInvocation:
        """Keep only the application, releasing its context before the provider call."""
        with app.app_context():
            return resolve(actor)

    return PolicyModelInstance(resolve_in_context)
