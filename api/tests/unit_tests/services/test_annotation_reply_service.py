"""Exercise both annotation reply actions using a network-free reservation store."""

from dataclasses import dataclass, field

import pytest

from services.annotation_reply_service import AnnotationReplyAction, AnnotationReplyJob, AnnotationReplyService


@dataclass
class _Jobs:
    events: list[str] = field(default_factory=list)
    reserved: str | None = None

    def require_app(self, *, tenant_id: str, app_id: str) -> None:
        assert (tenant_id, app_id) == ("tenant", "app")
        self.events.append("admit")

    def reserve(self, *, tenant_id: str, app_id: str, action: AnnotationReplyAction, job_id: str) -> str:
        assert (tenant_id, app_id) == ("tenant", "app")
        self.events.append(f"reserve-{action}")
        self.reserved = self.reserved or job_id
        return self.reserved

    def get(
        self, *, tenant_id: str, app_id: str, action: AnnotationReplyAction, job_id: str
    ) -> AnnotationReplyJob | None:
        raise AssertionError(f"Unexpected status read for {tenant_id}/{app_id}/{action}/{job_id}")

    def fail(self, *, tenant_id: str, app_id: str, action: AnnotationReplyAction, job_id: str, error_msg: str) -> None:
        assert (tenant_id, app_id, job_id, error_msg) == ("tenant", "app", self.reserved, "offline")
        self.events.append(f"fail-{action}")


@pytest.mark.parametrize("action", ["enable", "disable"])
@pytest.mark.parametrize("failure", [False, True])
def test_configuration_dispatch_and_reservation(action: AnnotationReplyAction, failure: bool) -> None:
    """Publish only fresh jobs and retain a failure against the same reservation."""
    jobs = _Jobs()
    calls: list[dict[str, object]] = []

    def send(**kwargs: object) -> None:
        calls.append(kwargs)
        if failure:
            raise RuntimeError("offline")

    service = AnnotationReplyService(apps=jobs, jobs=jobs, enable_task=send, disable_task=send)

    def configure() -> AnnotationReplyJob:
        return service.configure(
            action=action,
            tenant_id="tenant",
            app_id="app",
            account_id="author",
            score_threshold=0.75,
            embedding_provider_name="provider",
            embedding_model_name="model",
        )

    if failure:
        with pytest.raises(RuntimeError, match="offline"):
            configure()
        assert jobs.events == ["admit", f"reserve-{action}", f"fail-{action}"]
    else:
        result = configure()
        assert result.job_status == "waiting"
        assert configure() == AnnotationReplyJob(result.job_id, "processing")
        assert jobs.events == ["admit", f"reserve-{action}"] * 2
    expected: dict[str, object] = {"tenant_id": "tenant", "app_id": "app", "job_id": jobs.reserved}
    if action == "enable":
        expected.update(
            user_id="author", score_threshold=0.75, embedding_provider_name="provider", embedding_model_name="model"
        )
    assert calls == [expected]
