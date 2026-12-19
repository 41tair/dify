"""Publish committed message ratings through the shared telemetry transport."""

from dataclasses import dataclass
from typing import NotRequired, TypedDict

from core.telemetry import TelemetryContext, emit
from enterprise.telemetry.contracts import SignalType, TelemetryCase
from services.entities.message_entities import MessageAccount, MessageActor, MessageFeedbackRecord


class FeedbackCreatedPayload(TypedDict):
    """``payload`` shape for ``TelemetryCase.FEEDBACK_CREATED``."""

    message_id: str
    app_id: str | None
    conversation_id: NotRequired[str | None]
    from_end_user_id: NotRequired[str | None]
    from_account_id: NotRequired[str | None]
    rating: NotRequired[str | None]
    from_source: NotRequired[str | None]
    content: NotRequired[str | None]


@dataclass(frozen=True)
class FeedbackCreatedEvent:
    context: TelemetryContext
    payload: FeedbackCreatedPayload
    case: TelemetryCase = TelemetryCase.FEEDBACK_CREATED
    signal_type: SignalType = SignalType.METRIC_LOG
    ce_eligible: bool = False


def publish_feedback(tenant_id: str, actor: MessageActor, feedback: MessageFeedbackRecord) -> None:
    """Report an already committed rating. The caller handles failures without retrying the write."""
    emit(
        FeedbackCreatedEvent(
            context=TelemetryContext(tenant_id=tenant_id),
            payload={
                "message_id": feedback.message_id,
                "app_id": feedback.app_id,
                "conversation_id": feedback.conversation_id,
                "from_end_user_id": None if isinstance(actor, MessageAccount) else actor.end_user_id,
                "from_account_id": actor.account_id if isinstance(actor, MessageAccount) else None,
                "rating": feedback.rating,
                "from_source": feedback.from_source,
                "content": feedback.content,
            },
        )
    )
