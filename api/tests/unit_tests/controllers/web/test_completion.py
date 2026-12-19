"""Unit tests for controllers.web.completion endpoints."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from inspect import unwrap
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask
from pydantic import ValidationError
from sqlalchemy.orm import Session
from werkzeug.exceptions import InternalServerError

from controllers.web import completion as completion_module
from controllers.web.completion import ChatApi, ChatStopApi, CompletionApi, CompletionStopApi
from controllers.web.error import (
    AgentNotPublishedError,
    CompletionRequestError,
    NotChatAppError,
    NotCompletionAppError,
    ProviderModelCurrentlyNotSupportError,
    ProviderNotInitializeError,
    ProviderQuotaExceededError,
)
from domain.model_runtime.errors import ModelCurrentlyNotSupportError, ProviderTokenNotInitError, QuotaExceededError
from graphon.model_runtime.errors.invoke import InvokeError
from models.model import AppMode
from runtime_contracts.agent_app import AgentAppNotPublishedError
from services.app_generate_service import AppGenerateService
from tests.helpers.unit.web_passport import passport_app, passport_user
from tests.unit_tests.core.workflow.knowledge_retrieval_test_utils import make_knowledge_retriever


@dataclass(frozen=True, slots=True)
class _ApplicationServicesStub:
    app_generation: AppGenerateService


@pytest.fixture(autouse=True)
def app_generation(monkeypatch: pytest.MonkeyPatch) -> AppGenerateService:
    service = AppGenerateService(knowledge_retrieval=make_knowledge_retriever())
    services = _ApplicationServicesStub(app_generation=service)
    monkeypatch.setattr(completion_module, "application_services", lambda: services)
    return service


@pytest.mark.parametrize(
    ("resource", "mode", "path"),
    [
        (CompletionApi, AppMode.COMPLETION, "/completion-messages"),
        (ChatApi, AppMode.CHAT, "/chat-messages"),
    ],
)
def test_unexpected_generation_error_hides_internal_details(
    app: Flask,
    resource: type[CompletionApi | ChatApi],
    mode: AppMode,
    path: str,
) -> None:
    error = RuntimeError("internal provider failure")
    with (
        patch("services.app_generate_service.AppGenerateService.generate", side_effect=error),
        app.test_request_context(path, method="POST", json={"inputs": {}, "query": "hello"}),
        pytest.raises(InternalServerError) as exc_info,
    ):
        resource().post(passport_app(mode), passport_user())

    assert exc_info.value.code == 500
    assert "internal provider failure" not in str(exc_info.value)
    assert exc_info.value.__context__ is error


# ---------------------------------------------------------------------------
# CompletionApi
# ---------------------------------------------------------------------------
class TestCompletionApi:
    def test_wrong_mode_raises(self, app: Flask) -> None:
        with app.test_request_context("/completion-messages", method="POST"):
            with pytest.raises(NotCompletionAppError):
                CompletionApi().post(passport_app(AppMode.CHAT), passport_user())

    @patch("controllers.web.completion.helper.compact_generate_response", return_value={"answer": "hi"})
    @patch("services.app_generate_service.AppGenerateService.generate")
    @patch("controllers.web.completion.web_ns")
    def test_happy_path(
        self,
        mock_ns: MagicMock,
        mock_gen: MagicMock,
        mock_compact: MagicMock,
        app: Flask,
    ) -> None:
        mock_ns.payload = {"inputs": dict[str, object](), "query": "test"}
        mock_gen.return_value = "response-obj"

        with app.test_request_context("/completion-messages", method="POST"):
            result = CompletionApi().post(passport_app(AppMode.COMPLETION), passport_user())

        assert result == {"answer": "hi"}
        assert "external_retrieval" not in mock_gen.call_args.kwargs

    @patch(
        "services.app_generate_service.AppGenerateService.generate",
        side_effect=ProviderTokenNotInitError(description="not init"),
    )
    @patch("controllers.web.completion.web_ns")
    def test_provider_not_init_error(self, mock_ns: MagicMock, mock_gen: MagicMock, app: Flask) -> None:
        mock_ns.payload = {"inputs": dict[str, object]()}

        with app.test_request_context("/completion-messages", method="POST"):
            with pytest.raises(ProviderNotInitializeError):
                CompletionApi().post(passport_app(AppMode.COMPLETION), passport_user())

    @patch(
        "services.app_generate_service.AppGenerateService.generate",
        side_effect=QuotaExceededError(),
    )
    @patch("controllers.web.completion.web_ns")
    def test_quota_exceeded_error(self, mock_ns: MagicMock, mock_gen: MagicMock, app: Flask) -> None:
        mock_ns.payload = {"inputs": dict[str, object]()}

        with app.test_request_context("/completion-messages", method="POST"):
            with pytest.raises(ProviderQuotaExceededError):
                CompletionApi().post(passport_app(AppMode.COMPLETION), passport_user())

    @patch(
        "services.app_generate_service.AppGenerateService.generate",
        side_effect=ModelCurrentlyNotSupportError(),
    )
    @patch("controllers.web.completion.web_ns")
    def test_model_not_support_error(self, mock_ns: MagicMock, mock_gen: MagicMock, app: Flask) -> None:
        mock_ns.payload = {"inputs": dict[str, object]()}

        with app.test_request_context("/completion-messages", method="POST"):
            with pytest.raises(ProviderModelCurrentlyNotSupportError):
                CompletionApi().post(passport_app(AppMode.COMPLETION), passport_user())


# ---------------------------------------------------------------------------
# CompletionStopApi
# ---------------------------------------------------------------------------
class TestCompletionStopApi:
    def test_wrong_mode_raises(self, app: Flask) -> None:
        with app.test_request_context("/completion-messages/task-1/stop", method="POST"):
            with pytest.raises(NotCompletionAppError):
                CompletionStopApi().post(passport_app(AppMode.CHAT), passport_user(), "task-1")

    @patch("controllers.web.completion.AppTaskService.stop_task")
    def test_stop_success(self, mock_stop: MagicMock, app: Flask) -> None:
        with app.test_request_context("/completion-messages/task-1/stop", method="POST"):
            result, status = CompletionStopApi().post(passport_app(AppMode.COMPLETION), passport_user(), "task-1")

        assert status == 200
        assert result == {"result": "success"}


# ---------------------------------------------------------------------------
# ChatApi
# ---------------------------------------------------------------------------
class TestChatApi:
    @pytest.mark.parametrize("conversation", [{}, {"conversation_id": None}, {"conversation_id": ""}])
    def test_new_chatflow_normalizes_conversation_before_generation(
        self, app: Flask, conversation: dict[str, str | None]
    ) -> None:
        connection_id = str(uuid.uuid4())
        revision = str(uuid.uuid4())
        with (
            patch("services.app_generate_service.AppGenerateService.generate", return_value={}) as generate,
            patch("services.conversation_service.ConversationService.get_conversation") as get_conversation,
            app.test_request_context(
                "/chat-messages",
                method="POST",
                json={
                    "inputs": {},
                    "query": "hello",
                    "connection_revision": revision,
                    "connections": {"tool-1": connection_id},
                    **conversation,
                },
            ),
        ):
            ChatApi().post(passport_app(AppMode.ADVANCED_CHAT), passport_user())

        args = generate.call_args.kwargs["args"]
        assert "conversation_id" not in args
        assert args["connections"] == {"tool-1": connection_id}
        assert args["connection_revision"] == revision
        get_conversation.assert_not_called()

    @pytest.mark.parametrize("conversation_id", ["not-a-uuid", " "])
    def test_invalid_conversation_is_rejected_before_generation(self, app: Flask, conversation_id: str) -> None:
        with (
            patch("services.app_generate_service.AppGenerateService.generate") as generate,
            app.test_request_context(
                "/chat-messages",
                method="POST",
                json={"inputs": {}, "query": "hello", "conversation_id": conversation_id},
            ),
            pytest.raises(ValidationError),
        ):
            ChatApi().post(passport_app(AppMode.ADVANCED_CHAT), passport_user())

        generate.assert_not_called()

    def test_wrong_mode_raises(self, app: Flask) -> None:
        with app.test_request_context("/chat-messages", method="POST"):
            with pytest.raises(NotChatAppError):
                ChatApi().post(passport_app(AppMode.COMPLETION), passport_user())

    @patch("controllers.web.completion.helper.compact_generate_response", return_value={"answer": "reply"})
    @patch("services.app_generate_service.AppGenerateService.generate")
    @patch("controllers.web.completion.web_ns")
    def test_happy_path(
        self,
        mock_ns: MagicMock,
        mock_gen: MagicMock,
        mock_compact: MagicMock,
        app: Flask,
    ) -> None:
        mock_ns.payload = {"inputs": dict[str, object](), "query": "hi"}
        mock_gen.return_value = "response"

        with app.test_request_context("/chat-messages", method="POST"):
            result = ChatApi().post(passport_app(AppMode.CHAT), passport_user())

        assert result == {"answer": "reply"}
        assert "external_retrieval" not in mock_gen.call_args.kwargs

    @patch(
        "services.app_generate_service.AppGenerateService.generate",
        side_effect=InvokeError(description="rate limit"),
    )
    @patch("controllers.web.completion.web_ns")
    def test_invoke_error_mapped(self, mock_ns: MagicMock, mock_gen: MagicMock, app: Flask) -> None:
        mock_ns.payload = {"inputs": dict[str, object](), "query": "x"}

        with app.test_request_context("/chat-messages", method="POST"):
            with pytest.raises(CompletionRequestError):
                ChatApi().post(passport_app(AppMode.CHAT), passport_user())

    @patch(
        "services.app_generate_service.AppGenerateService.generate",
        side_effect=AgentAppNotPublishedError("Agent has not been published"),
    )
    @patch("controllers.web.completion.web_ns")
    def test_agent_not_published_error_mapped(self, mock_ns: MagicMock, mock_gen: MagicMock, app: Flask) -> None:
        mock_ns.payload = {"inputs": dict[str, object](), "query": "x"}
        app_model = passport_app(AppMode.AGENT)

        with app.test_request_context("/chat-messages", method="POST"):
            with pytest.raises(AgentNotPublishedError):
                ChatApi().post(app_model, passport_user())

    @patch("services.app_generate_service.AppGenerateService.generate", return_value="response")
    @patch("services.conversation_service.ConversationService.get_conversation")
    @patch("controllers.web.completion.web_ns")
    def test_conversation_validation_uses_request_session(
        self,
        mock_ns: MagicMock,
        mock_get_conversation: MagicMock,
        mock_generate: MagicMock,
        app: Flask,
        unbound_session: Session,
    ) -> None:
        mock_ns.payload = {
            "inputs": dict[str, object](),
            "query": "hi",
            "conversation_id": str(uuid.uuid4()),
        }
        session = unbound_session

        with app.test_request_context("/chat-messages", method="POST"):
            unwrap(ChatApi.post)(ChatApi(), session, passport_app(AppMode.CHAT), passport_user())

        assert mock_get_conversation.call_args.kwargs["session"] is session
        assert "external_retrieval" not in mock_generate.call_args.kwargs
        assert mock_get_conversation.call_args.kwargs["conversation_id"] == mock_ns.payload["conversation_id"]
        assert mock_generate.call_args.kwargs["args"]["conversation_id"] == mock_ns.payload["conversation_id"]


# ---------------------------------------------------------------------------
# ChatStopApi
# ---------------------------------------------------------------------------
class TestChatStopApi:
    def test_wrong_mode_raises(self, app: Flask) -> None:
        with app.test_request_context("/chat-messages/task-1/stop", method="POST"):
            with pytest.raises(NotChatAppError):
                ChatStopApi().post(passport_app(AppMode.COMPLETION), passport_user(), "task-1")

    @patch("controllers.web.completion.AppTaskService.stop_task")
    def test_stop_success(self, mock_stop: MagicMock, app: Flask) -> None:
        with app.test_request_context("/chat-messages/task-1/stop", method="POST"):
            result, status = ChatStopApi().post(passport_app(AppMode.CHAT), passport_user(), "task-1")

        assert status == 200
        assert result == {"result": "success"}
