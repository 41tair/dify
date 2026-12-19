import inspect
from collections.abc import Callable
from dataclasses import replace

import pytest
from flask import Flask
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge, ServiceUnavailable

from controllers.inner_api.knowledge_fs.background import KnowledgeFSBackgroundHealthApi, KnowledgeFSBackgroundJobApi
from extensions.application_services.knowledge_fs import KnowledgeFSInnerServices
from services.knowledge_fs.background_contract import BackgroundJobPayload
from tests.helpers.unit.knowledge_fs_inner import bind_inner

JOB = {
    "id": "018f0d60-7a49-7cc2-9c1b-5b36f18f8a01",
    "type": "document.compile",
    "payload": {"attemptId": "018f0d60-7a49-7cc2-9c1b-5b36f18f8a02"},
}


@pytest.fixture
def deliveries(app: Flask, inner: KnowledgeFSInnerServices) -> list[tuple[BackgroundJobPayload, bool]]:
    sent: list[tuple[BackgroundJobPayload, bool]] = []
    background = replace(
        inner.background,
        enabled=lambda: True,
        uses_priority=lambda: True,
        now=lambda: 1,
        send=lambda job, priority: sent.append((job, priority)),
    )
    bind_inner(app, replace(inner, background=background))
    return sent


def test_publication_acknowledges_only_the_validated_locator(
    app: Flask, deliveries: list[tuple[BackgroundJobPayload, bool]]
) -> None:
    schema = BackgroundJobPayload.model_json_schema()
    assert schema["properties"]["priority"]["enum"] == ["normal", "high"]
    assert schema["properties"]["priority"]["default"] == "normal"
    handler = KnowledgeFSBackgroundJobApi()
    with app.test_request_context(json={**JOB, "priority": "high"}):
        response = inspect.unwrap(handler.post)(handler)
    assert response.status_code == 202
    assert response.get_data() == b""
    [(job, priority)] = deliveries
    assert priority
    assert job.priority == "high"
    assert job.model_dump(mode="json", exclude={"run_after"}) == {**JOB, "attempts": 1}


@pytest.mark.parametrize("extra", [{"command": "anything"}, {"runAfter": 86_401_001}])
def test_invalid_locator_never_reaches_broker(
    app: Flask, deliveries: list[tuple[BackgroundJobPayload, bool]], extra: dict[str, object]
) -> None:
    handler = KnowledgeFSBackgroundJobApi()
    with app.test_request_context(json={**JOB, **extra}), pytest.raises(BadRequest):
        inspect.unwrap(handler.post)(handler)
    assert deliveries == []


def test_publisher_readiness_is_closed_before_rollout(
    app: Flask, inner: KnowledgeFSInnerServices, config_overrides: Callable[..., None]
) -> None:
    probes: list[bool] = []
    background = replace(inner.background, probe=lambda: probes.append(True))
    bind_inner(app, replace(inner, background=background))
    handler = KnowledgeFSBackgroundHealthApi()
    config_overrides(KNOWLEDGE_FS_BACKGROUND_WORKER_ENABLED=False)
    with pytest.raises(ServiceUnavailable):
        inspect.unwrap(handler.get)(handler)
    assert probes == []
    config_overrides(KNOWLEDGE_FS_BACKGROUND_WORKER_ENABLED=True)
    assert inspect.unwrap(handler.get)(handler).status_code == 204
    assert probes == [True]


def test_oversized_locator_is_rejected_before_json_parsing(app: Flask) -> None:
    handler = KnowledgeFSBackgroundJobApi()
    with app.test_request_context(json={"body": "x" * 17000}), pytest.raises(RequestEntityTooLarge):
        inspect.unwrap(handler.post)(handler)


@pytest.mark.parametrize("failure", [OSError, ValueError])
def test_broker_outage_never_acknowledges_readiness_or_publication(
    app: Flask, inner: KnowledgeFSInnerServices, failure: type[Exception]
) -> None:
    def offline(*_args: object) -> None:
        raise failure("offline")

    background = replace(inner.background, enabled=lambda: True, probe=offline, send=offline)
    bind_inner(app, replace(inner, background=background))
    health = KnowledgeFSBackgroundHealthApi()
    job = KnowledgeFSBackgroundJobApi()
    with pytest.raises(ServiceUnavailable):
        inspect.unwrap(health.get)(health)
    with app.test_request_context(json=JOB), pytest.raises(ServiceUnavailable):
        inspect.unwrap(job.post)(job)
