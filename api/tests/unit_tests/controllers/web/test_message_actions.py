"""Unit tests for controllers.web.message — feedback, more-like-this, suggested questions."""

from __future__ import annotations

import inspect
from dataclasses import dataclass, field
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from flask import Flask

from controllers.common.controller_schemas import MessageFeedbackPayload
from controllers.common.errors import NotFoundError
from controllers.service_api.app import message as service_message
from controllers.web import message as message_module
from controllers.web.error import (
    AppMoreLikeThisDisabledError,
    NotChatAppError,
    NotCompletionAppError,
)
from controllers.web.message import (
    MessageFeedbackApi,
    MessageMoreLikeThisApi,
    MessageMoreLikeThisQuery,
    MessageSuggestedQuestionApi,
)
from domain.model_runtime.errors import (
    InsufficientHostedCreditsError,
    ModelCurrentlyNotSupportError,
    ProviderTokenNotInitError,
    QuotaExceededError,
)
from machinery.context import ServiceApiEndUserContext
from models.enums import FeedbackRating
from models.model import AppMode
from services.entities.message_entities import MessageActor, MoreLikeThisResponse, SuggestedQuestionsInvokeFrom
from services.errors.app import MoreLikeThisDisabledError
from services.errors.message import MessageNotExistsError
from tests.helpers.unit.web_passport import passport_app, passport_user


@dataclass
class _MessageFeedbacksFake:
    error: Exception | None = None
    calls: list[str] = field(default_factory=list)

    def set_feedback(
        self,
        *,
        app_id: str,
        app_owner_tenant_id: str,
        actor: MessageActor,
        message_id: str,
        rating: FeedbackRating | None,
        content: str | None,
    ) -> None:
        del app_id, app_owner_tenant_id, actor, rating, content
        self.calls.append(message_id)
        if self.error is not None:
            raise self.error


@dataclass
class _MessageMoreLikeThisFake:
    response: MoreLikeThisResponse = field(default_factory=lambda: {"answer": "similar"})
    error: Exception | None = None
    calls: list[str] = field(default_factory=list)

    def generate(
        self,
        *,
        app_id: str,
        app_owner_tenant_id: str,
        actor: MessageActor,
        message_id: str,
        streaming: bool,
    ) -> MoreLikeThisResponse:
        del app_id, app_owner_tenant_id, actor, streaming
        self.calls.append(message_id)
        if self.error is not None:
            raise self.error
        return self.response


@dataclass
class _MessageSuggestedQuestionsFake:
    response: list[str] = field(default_factory=list)
    error: Exception | None = None
    calls: list[str] = field(default_factory=list)

    def get_suggested_questions(
        self,
        *,
        app_id: str,
        app_owner_tenant_id: str,
        expected_app_mode: str,
        actor: MessageActor,
        invoke_from: SuggestedQuestionsInvokeFrom,
        message_id: str,
    ) -> list[str]:
        del app_id, app_owner_tenant_id, expected_app_mode, actor, invoke_from
        self.calls.append(message_id)
        if self.error is not None:
            raise self.error
        return self.response


@dataclass(frozen=True, slots=True)
class _ApplicationServicesStub:
    message_feedbacks: _MessageFeedbacksFake
    message_more_like_this: _MessageMoreLikeThisFake
    message_suggested_questions: _MessageSuggestedQuestionsFake


@pytest.fixture(autouse=True)
def message_services(app: Flask, monkeypatch: pytest.MonkeyPatch) -> _ApplicationServicesStub:
    services = _ApplicationServicesStub(
        message_feedbacks=_MessageFeedbacksFake(),
        message_more_like_this=_MessageMoreLikeThisFake(),
        message_suggested_questions=_MessageSuggestedQuestionsFake(),
    )
    monkeypatch.setitem(app.extensions, "application_services", services)
    return services


# Supply validated payloads and admitted identities to the handlers.
_feedback_post = inspect.unwrap(MessageFeedbackApi.post)
_more_like_this_get = inspect.unwrap(MessageMoreLikeThisApi.get)


# ---------------------------------------------------------------------------
# MessageFeedbackApi
# ---------------------------------------------------------------------------
class TestMessageFeedbackApi:
    def test_feedback_success(self, message_services: _ApplicationServicesStub, app: Flask) -> None:
        payload = MessageFeedbackPayload.model_validate({"rating": "like", "content": "great"})
        msg_id = uuid4()

        with app.test_request_context(f"/messages/{msg_id}/feedbacks", method="POST"):
            result = _feedback_post(MessageFeedbackApi(), payload, passport_app(AppMode.CHAT), passport_user(), msg_id)

        assert result == {"result": "success"}
        assert message_services.message_feedbacks.calls == [str(msg_id)]

    def test_feedback_null_rating(self, app: Flask) -> None:
        payload = MessageFeedbackPayload.model_validate({"rating": None})
        msg_id = uuid4()

        with app.test_request_context(f"/messages/{msg_id}/feedbacks", method="POST"):
            result = _feedback_post(MessageFeedbackApi(), payload, passport_app(AppMode.CHAT), passport_user(), msg_id)

        assert result == {"result": "success"}

    def test_feedback_message_not_found(self, message_services: _ApplicationServicesStub, app: Flask) -> None:
        payload = MessageFeedbackPayload.model_validate({"rating": "dislike"})
        msg_id = uuid4()
        message_services.message_feedbacks.error = MessageNotExistsError()

        with app.test_request_context(f"/messages/{msg_id}/feedbacks", method="POST"):
            with pytest.raises(NotFoundError, match="Message Not Exists"):
                _feedback_post(MessageFeedbackApi(), payload, passport_app(AppMode.CHAT), passport_user(), msg_id)


# ---------------------------------------------------------------------------
# MessageMoreLikeThisApi
# ---------------------------------------------------------------------------
class TestMessageMoreLikeThisApi:
    def test_wrong_mode_raises(self, app: Flask) -> None:
        msg_id = uuid4()
        query = MessageMoreLikeThisQuery.model_validate({"response_mode": "blocking"})
        with app.test_request_context(f"/messages/{msg_id}/more-like-this?response_mode=blocking"):
            with pytest.raises(NotCompletionAppError):
                _more_like_this_get(
                    MessageMoreLikeThisApi(), query, passport_app(AppMode.CHAT), passport_user(), msg_id
                )

    @patch("controllers.web.message.helper.compact_generate_response", return_value={"answer": "similar"})
    def test_happy_path(
        self,
        mock_compact: MagicMock,
        message_services: _ApplicationServicesStub,
        app: Flask,
    ) -> None:
        msg_id = uuid4()
        query = MessageMoreLikeThisQuery.model_validate({"response_mode": "blocking"})

        with app.test_request_context(f"/messages/{msg_id}/more-like-this?response_mode=blocking"):
            result = _more_like_this_get(
                MessageMoreLikeThisApi(), query, passport_app(AppMode.COMPLETION), passport_user(), msg_id
            )

        assert result == {"answer": "similar"}
        mock_compact.assert_called_once()
        assert message_services.message_more_like_this.calls == [str(msg_id)]

    def test_message_not_found(self, message_services: _ApplicationServicesStub, app: Flask) -> None:
        msg_id = uuid4()
        query = MessageMoreLikeThisQuery.model_validate({"response_mode": "blocking"})
        message_services.message_more_like_this.error = MessageNotExistsError()
        with app.test_request_context(f"/messages/{msg_id}/more-like-this?response_mode=blocking"):
            with pytest.raises(NotFoundError, match="Message Not Exists"):
                _more_like_this_get(
                    MessageMoreLikeThisApi(), query, passport_app(AppMode.COMPLETION), passport_user(), msg_id
                )

    def test_feature_disabled(self, message_services: _ApplicationServicesStub, app: Flask) -> None:
        msg_id = uuid4()
        query = MessageMoreLikeThisQuery.model_validate({"response_mode": "blocking"})
        message_services.message_more_like_this.error = MoreLikeThisDisabledError()
        with app.test_request_context(f"/messages/{msg_id}/more-like-this?response_mode=blocking"):
            with pytest.raises(AppMoreLikeThisDisabledError):
                _more_like_this_get(
                    MessageMoreLikeThisApi(), query, passport_app(AppMode.COMPLETION), passport_user(), msg_id
                )


# ---------------------------------------------------------------------------
# MessageSuggestedQuestionApi
# ---------------------------------------------------------------------------
class TestMessageSuggestedQuestionApi:
    def test_wrong_mode_raises(self, app: Flask) -> None:
        msg_id = uuid4()
        with app.test_request_context(f"/messages/{msg_id}/suggested-questions"):
            with pytest.raises(NotChatAppError):
                MessageSuggestedQuestionApi().get(passport_app(AppMode.COMPLETION), passport_user(), msg_id)

    def test_happy_path(self, message_services: _ApplicationServicesStub, app: Flask) -> None:
        msg_id = uuid4()
        message_services.message_suggested_questions.response = ["What about X?", "Tell me more about Y."]

        with app.test_request_context(f"/messages/{msg_id}/suggested-questions"):
            result = MessageSuggestedQuestionApi().get(passport_app(AppMode.CHAT), passport_user(), msg_id)

        assert result["data"] == ["What about X?", "Tell me more about Y."]

    def test_message_not_found(self, message_services: _ApplicationServicesStub, app: Flask) -> None:
        msg_id = uuid4()
        message_services.message_suggested_questions.error = MessageNotExistsError()
        with app.test_request_context(f"/messages/{msg_id}/suggested-questions"):
            with pytest.raises(NotFoundError, match="Message not found"):
                MessageSuggestedQuestionApi().get(passport_app(AppMode.CHAT), passport_user(), msg_id)


@pytest.mark.parametrize(
    ("failure", "web_error", "service_error"),
    [
        (
            ProviderTokenNotInitError("missing token"),
            message_module.ProviderNotInitializeError,
            service_message.ProviderNotInitializeError,
        ),
        (QuotaExceededError(), message_module.ProviderQuotaExceededError, service_message.ProviderQuotaExceededError),
        (
            InsufficientHostedCreditsError(),
            message_module.ProviderQuotaExceededError,
            service_message.ProviderQuotaExceededError,
        ),
        (
            ModelCurrentlyNotSupportError(),
            message_module.ProviderModelCurrentlyNotSupportError,
            service_message.ProviderModelCurrentlyNotSupportError,
        ),
    ],
)
def test_suggestions_translate_shared_model_errors_for_each_surface(
    message_services: _ApplicationServicesStub,
    failure: Exception,
    web_error: type[Exception],
    service_error: type[Exception],
) -> None:
    message_services.message_suggested_questions.error = failure
    message_id = uuid4()
    with pytest.raises(web_error):
        MessageSuggestedQuestionApi().get(passport_app("agent"), passport_user(), message_id)
    context = ServiceApiEndUserContext(tenant_id="tenant-1", app_id="app-1", end_user_id="eu-1", app_mode="agent")
    with pytest.raises(service_error):
        inspect.unwrap(service_message.MessageSuggestedApi.get)(
            service_message.MessageSuggestedApi(), context, message_id
        )
    assert message_services.message_suggested_questions.calls == [str(message_id), str(message_id)]
