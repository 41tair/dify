"""Append-only persistence contract for actual send results."""

from __future__ import annotations

from typing import Protocol

from domain.human_input_v2.delivery import DeliveryAttempt, DeliveryAttemptCreateParams


class DeliveryAttemptRepository(Protocol):
    """Send history bound to a caller-verified tenant and form.

    Every read and write preserves both owner predicates. Callers own the
    transaction; implementations never commit or roll it back. Actual sending
    happens before recording, outside this repository's transaction. No queued
    state, scheduling, provider selection, or delivery mutation is implied.
    All timestamps are naive UTC.
    """

    def record_attempt(self, delivery_id: str, params: DeliveryAttemptCreateParams) -> DeliveryAttempt | None:
        """Append one result with generated ID and timestamps.

        Return None if the delivery is absent from the bound tenant/form.
        Initial sends, automatic retries, and manual resends each append a new
        attempt for the original delivery, without overwriting prior results.
        Calling this twice records two attempts; callers invoke it once per
        actual send. Current channel configuration and binding belong to callers.
        """
        ...
