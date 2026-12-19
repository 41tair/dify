"""Exercise admitted Web and API modes against the real handlers before persistence."""

from dataclasses import dataclass, field
from inspect import unwrap
from uuid import uuid4

import pytest
from flask import Flask

from controllers.common.controller_schemas import MessageListQuery
from controllers.service_api.app import conversation, message
from controllers.service_api.app.error import NotChatAppError
from controllers.web import conversation as web_conversation
from controllers.web.error import NotChatAppError as WebNotChatAppError
from machinery.context import ServiceApiEndUserContext
from services.conversation_variable_query import ConversationVariablePage
from services.entities.conversation_entities import ConversationPage, EndUserConversationScope
from services.entities.message_entities import MessageEndUser, MessagePage, MessageRecord
from tests.helpers.unit.web_passport import passport_app, passport_user


@dataclass
class _Conversations:
    scopes: list[tuple[EndUserConversationScope, str]] = field(default_factory=list)

    def get_page(
        self, *, scope: EndUserConversationScope, invoke_from: str, limit: int, **_kwargs: object
    ) -> ConversationPage:
        self.scopes.append((scope, invoke_from))
        return ConversationPage(tenant_id=scope.tenant_id, limit=limit, has_more=False, data=())


@dataclass
class _Messages:
    actors: list[MessageEndUser] = field(default_factory=list)

    def get_page(self, *, actor: MessageEndUser, limit: int, **_kwargs: object) -> MessagePage[MessageRecord]:
        self.actors.append(actor)
        return MessagePage(limit=limit, has_more=False, data=())


@dataclass
class _Variables:
    def get_page(self, *, limit: int, **_kwargs: object) -> ConversationVariablePage:
        return ConversationVariablePage(limit=limit, has_more=False, data=())


@dataclass
class _Services:
    conversation_queries: _Conversations = field(default_factory=_Conversations)
    message_queries: _Messages = field(default_factory=_Messages)
    conversation_variables: _Variables = field(default_factory=_Variables)


def _context(mode: str) -> ServiceApiEndUserContext:
    return ServiceApiEndUserContext(app_id="app-1", tenant_id="tenant-1", end_user_id="eu-1", app_mode=mode)


@pytest.mark.parametrize("mode", ["chat", "agent-chat", "advanced-chat", "agent"])
def test_history_allows_agent_and_keeps_web_and_service_scopes_distinct(
    app: Flask,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    services = _Services()
    monkeypatch.setitem(app.extensions, "application_services", services)
    ctx = _context(mode)
    with app.test_request_context("/"):
        unwrap(web_conversation.ConversationListApi.get)(
            web_conversation.ConversationListApi(), passport_app(mode), passport_user()
        )
    unwrap(conversation.ConversationApi.get)(conversation.ConversationApi(), conversation.ConversationListQuery(), ctx)
    scope = EndUserConversationScope(app_id=ctx.app_id, tenant_id=ctx.tenant_id, end_user_id=ctx.end_user_id)
    assert services.conversation_queries.scopes == [(scope, "web-app"), (scope, "service-api")]
    unwrap(message.MessageListApi.get)(message.MessageListApi(), MessageListQuery(conversation_id=str(uuid4())), ctx)
    assert services.message_queries.actors == [MessageEndUser(end_user_id=ctx.end_user_id, is_web_app=False)]
    read_variables = unwrap(conversation.ConversationVariablesApi.get)
    args = (conversation.ConversationVariablesApi(), conversation.ConversationVariablesQuery(), ctx, uuid4())
    if mode == "agent":
        with pytest.raises(NotChatAppError):
            read_variables(*args)
    else:
        assert read_variables(*args)["data"] == []


@pytest.mark.parametrize("mode", ["completion", "workflow", "channel"])
def test_wrong_mode_rejects_history_before_any_query(app: Flask, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    services = _Services()
    monkeypatch.setitem(app.extensions, "application_services", services)
    ctx = _context(mode)
    with app.test_request_context("/?limit=0"), pytest.raises(WebNotChatAppError):
        unwrap(web_conversation.ConversationListApi.get)(
            web_conversation.ConversationListApi(), passport_app(mode), passport_user()
        )
    with pytest.raises(NotChatAppError):
        unwrap(conversation.ConversationApi.get)(
            conversation.ConversationApi(), conversation.ConversationListQuery(), ctx
        )
    with pytest.raises(NotChatAppError):
        unwrap(message.MessageListApi.get)(
            message.MessageListApi(), MessageListQuery(conversation_id=str(uuid4())), ctx
        )
    assert services.conversation_queries.scopes == []
    assert services.message_queries.actors == []


def test_unknown_mode_retains_the_distinct_service_api_error_paths() -> None:
    ctx = _context("not-a-mode")
    with pytest.raises(ValueError, match="invalid mode value not-a-mode"):
        unwrap(conversation.ConversationApi.get)(
            conversation.ConversationApi(), conversation.ConversationListQuery(), ctx
        )
    with pytest.raises(NotChatAppError):
        unwrap(message.MessageListApi.get)(
            message.MessageListApi(), MessageListQuery(conversation_id=str(uuid4())), ctx
        )
