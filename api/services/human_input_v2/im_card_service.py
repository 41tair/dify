"""Fan out post-submission updates and replace each exact delivered IM card."""

import logging
from collections.abc import Callable
from contextlib import closing

from domain.human_input_v2.delivery import IMMessageType, IMUserTargetSnapshot
from domain.human_input_v2.form import Form
from domain.human_input_v2.im_protocols import IMProviderAdapter
from domain.human_input_v2.im_provider import ReplacementErrorKind, StaticCardIntent
from domain.human_input_v2.values import TenantId
from services.human_input_v2.delivery_contracts import CardReads
from services.human_input_v2.im_channel_contracts import IMChannel

logger = logging.getLogger(__name__)


class IMCardUpdateRetryableError(Exception):
    """A card replacement needs another independent follow-up attempt."""


class HumanInputIMCardService:
    def __init__(
        self,
        *,
        reads: CardReads,
        publish: Callable[[Form, str], None],
        adapter: Callable[[TenantId, IMChannel], IMProviderAdapter],
        render: Callable[[Form], str],
    ) -> None:
        self._reads = reads
        self._publish = publish
        self._adapter = adapter
        self._render = render

    def enqueue_updates(self, form: Form) -> None:
        deliveries = self._reads.list_deliveries(form)
        for delivery in deliveries:
            target = delivery.target_snapshot
            if (
                not isinstance(target, IMUserTargetSnapshot)
                or target.message_type != IMMessageType.CARD
                or target.message_locator is None
            ):
                continue
            self._publish(form, delivery.id)

    def update_card(self, *, tenant_id: TenantId, form_id: str, delivery_id: str) -> None:
        current = self._reads.submitted_card(tenant_id, form_id, delivery_id)
        if current is None:
            return
        form, target, channel = current
        if target.message_locator is None:
            return
        if (
            channel is None
            or channel.provider != target.im_provider
            or channel.provider_tenant_id != target.im_tenant_id
        ):
            logger.warning(
                "Human Input IM card channel unavailable tenant_id=%s form_id=%s delivery_id=%s",
                tenant_id,
                form_id,
                delivery_id,
            )
            return

        intent = _submitted_card_intent(form, self._render(form))
        with closing(self._adapter(tenant_id, channel)) as adapter:
            cards = adapter.dynamic_card_messaging
            if cards is None:
                return
            # Replacing the same exact card with the committed presentation
            # is idempotent across task retries and broker redelivery.
            failure = cards.replace_with_static(target.message_locator, intent)
            if failure is None:
                logger.info(
                    "Human Input IM card updated tenant_id=%s form_id=%s delivery_id=%s",
                    tenant_id,
                    form_id,
                    delivery_id,
                )
                return
            logger.warning(
                "Human Input IM card update failed tenant_id=%s form_id=%s delivery_id=%s kind=%s",
                tenant_id,
                form_id,
                delivery_id,
                failure.kind,
            )
            if failure.kind == ReplacementErrorKind.UNKNOWN:
                raise IMCardUpdateRetryableError(f"Human Input IM card update failed delivery_id={delivery_id}")


def _submitted_card_intent(form: Form, content: str) -> StaticCardIntent:
    submission = form.submission
    assert submission is not None, "A submitted form must retain its accepted submission"
    action = next(action for action in form.resolved_form.actions if action.id == submission.selected_action_id)
    sections = [form.resolved_form.title, content, f"Submitted: {action.title}"]
    return StaticCardIntent("\n\n".join(section for section in sections if section))
