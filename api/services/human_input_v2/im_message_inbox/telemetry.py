"""Low-cardinality, payload-free observability for durable IM callback intake."""

from __future__ import annotations

from enum import StrEnum
from typing import Protocol

from domain.human_input_v2.entities import IMProvider


class IMInboxMetricKind(StrEnum):
    """Stable event dimensions emitted during callback intake."""

    ACCEPTANCE = "acceptance"
    DUPLICATE = "duplicate"
    ACCEPTANCE_FAILURE = "acceptance_failure"
    DISPATCH_FAILURE = "dispatch_failure"


class IMInboxMetrics(Protocol):
    """Metrics port that cannot receive record payloads or credentials."""

    def record(
        self,
        kind: IMInboxMetricKind,
        *,
        provider: IMProvider | None,
        outcome: str | None = None,
    ) -> None:
        """Increment one low-cardinality intake metric."""


class NoopIMInboxMetrics:
    """Explicit metrics dependency for deployments that disable telemetry."""

    def record(
        self,
        kind: IMInboxMetricKind,
        *,
        provider: IMProvider | None,
        outcome: str | None = None,
    ) -> None:
        return None
