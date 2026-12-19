"""Admission and scheduling for KnowledgeFS durable outbox deliveries."""

from collections.abc import Callable
from dataclasses import dataclass

from services.knowledge_fs.background_contract import (
    BackgroundDeliveryDisabledError,
    BackgroundJobPayload,
    BackgroundScheduleError,
)


@dataclass(frozen=True, slots=True)
class BackgroundPublicationService:
    """Only enabled deployments may probe or publish. Delivery failures remain retryable by the outbox."""

    enabled: Callable[[], bool]
    uses_priority: Callable[[], bool]
    now: Callable[[], float]
    send: Callable[[BackgroundJobPayload, bool], None]
    probe: Callable[[], None]

    def _require_enabled(self) -> None:
        """Reject disabled workers before scheduling or broker access."""
        if not self.enabled():
            raise BackgroundDeliveryDisabledError("KnowledgeFS Celery delivery is not enabled")

    def check_ready(self) -> None:
        """Probe the enabled broker once and propagate any readiness failure."""
        self._require_enabled()
        self.probe()

    def publish(self, job: BackgroundJobPayload) -> None:
        """Accept validated locators up to a day ahead. Return only after broker acceptance."""
        self._require_enabled()
        if job.run_after is not None and job.run_after > int(self.now() * 1000) + 86_400_000:
            raise BackgroundScheduleError("Background job delay exceeds the transport envelope")
        priority = job.type == "document.compile" and self.uses_priority() and job.priority == "high"
        self.send(job, priority)
