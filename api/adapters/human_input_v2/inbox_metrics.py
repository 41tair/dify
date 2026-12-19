"""Low-cardinality, payload-free observability for durable IM callback intake."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from configs import dify_config
from domain.human_input_v2.entities import IMProvider
from services.human_input_v2.im_message_inbox.telemetry import IMInboxMetricKind

if TYPE_CHECKING:
    from opentelemetry.metrics import Counter

logger = logging.getLogger(__name__)


class OpenTelemetryIMInboxMetrics:
    """OpenTelemetry adapter with stable, low-cardinality dimensions."""

    _events: Counter | None

    def __init__(self) -> None:
        self._events = None
        if not dify_config.ENABLE_OTEL:
            return
        try:
            from opentelemetry.metrics import get_meter

            meter = get_meter("im_message_inbox", version=dify_config.project.version)
            self._events = meter.create_counter(
                "im_message_inbox_events_total",
                description="Durable IM callback intake events.",
                unit="{event}",
            )
        except Exception:
            logger.exception("Failed to initialize IM inbox metrics")

    def record(
        self,
        kind: IMInboxMetricKind,
        *,
        provider: IMProvider | None,
        outcome: str | None = None,
    ) -> None:
        if self._events is None:
            return
        attributes = {"kind": kind.value, "provider": provider.value if provider is not None else "unknown"}
        if outcome is not None:
            attributes["outcome"] = outcome
        self._events.add(1, attributes)
