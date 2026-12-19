"""Admitted Builder sessions, workspace policy projections and optional Console probes."""

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from domain.dify_builder.contract import KnowledgeChoiceDisabledReason
from domain.dify_builder.models import Actor
from services.dify_builder.application.access import AppAccess
from services.dify_builder.application.cognition_policy import CognitionPolicy, CognitionPolicyService
from services.dify_builder.service import DifyBuilderService

logger = logging.getLogger(__name__)


class KnowledgeOption(Protocol):
    """Public fields from the existing member-visible catalogue."""

    @property
    def id(self) -> str: ...
    @property
    def label(self) -> str: ...
    @property
    def disabled_reason(self) -> KnowledgeChoiceDisabledReason | None: ...


class PingModel(Protocol):
    def __call__(self, tenant_id: str, model_config: dict[str, Any] | None, *, account_id: str) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True, kw_only=True)
class BuilderConsole:
    """Share stateless dependencies across requests. Resolve feature state and model health on each call."""

    sessions: DifyBuilderService
    policy: CognitionPolicyService
    authorize: Callable[[Actor, str, AppAccess], None]
    policy_enabled: Callable[[], bool]
    require_feature: Callable[[Actor], None]
    require_idle: Callable[[], None]
    ping_model: PingModel
    search_choices: Callable[[str, str, str, int, int], tuple[Sequence[KnowledgeOption], bool]]

    def admin_policy(self, actor: Actor) -> dict[str, object]:
        """Require admin membership and expose only public model settings."""
        return self.policy.availability(actor, admin=True).projection()

    def update_policy(self, actor: Actor, policy: CognitionPolicy, *, expected_revision: int) -> dict[str, object]:
        """Project the committed revision with its live model health."""
        return self.policy.put_status(actor, policy, expected_revision=expected_revision).projection()

    def app_availability(self, actor: Actor, app_id: str) -> dict[str, object]:
        """Authorize the target before probing any model."""
        return self.policy.app_availability(actor, app_id).projection()

    def ping(self, actor: Actor, model_config: dict[str, Any] | None) -> dict[str, Any]:
        """Report model failures in the probe result without turning them into request failures."""
        try:
            return self.ping_model(actor.tenant_id, model_config, account_id=actor.account_id)
        except Exception as exc:
            logger.warning("dify_builder agent ping failed: %s", exc)
            return {"ok": False, "error": str(exc)}

    def knowledge(self, actor: Actor, query: str, page: int, limit: int) -> dict[str, object]:
        """Page the existing catalogue under the admitted workspace and account."""
        choices, has_more = self.search_choices(actor.tenant_id, actor.account_id, query, page, limit)
        return {"data": choices, "has_more": has_more, "page": page}
