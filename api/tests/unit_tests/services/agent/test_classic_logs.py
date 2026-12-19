"""Regression coverage for persisted historical Classic Agent tool logs."""

from __future__ import annotations

import json
from datetime import datetime

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session, sessionmaker

from machinery.context import AppRequestContext, RequestContext
from models import App
from models.enums import CreatorUserRole
from models.model import AppMode, AppModelConfig, Conversation, ConversationFromSource, Message, MessageAgentThought
from repositories.app.console_repository import ConsoleAppRepository
from services import agent_service
from services.agent.classic_log_contracts import ClassicLogResult
from services.agent.classic_logs import ClassicAgentLogs
from tests.helpers.unit.model_factories import make_account, make_app, make_conversation, make_end_user, make_message

_NOW = datetime(2026, 1, 1)


def _read_log(app: App, conversation_id: str, message_id: str, session: Session) -> ClassicLogResult:
    """Read the persisted log through the production query and tool adapters after App admission."""
    context = RequestContext("request", None, "account-1", app.tenant_id)
    scope = AppRequestContext(tenant_id=app.tenant_id, app_id=app.id)
    logs = ClassicAgentLogs(
        reader=ConsoleAppRepository(session_factory=sessionmaker(session.get_bind())), tools=agent_service.AgentService
    )
    return logs.get(context, scope, conversation_id=conversation_id, message_id=message_id)


def _persist_log(session: Session, *, tool_still_configured: bool = False, end_user: bool = False) -> App:
    account = make_account(name="Executor", timezone="UTC")
    config = AppModelConfig(
        app_id="app-1",
        model=json.dumps({"provider": "openai", "name": "gpt-4", "mode": "chat"}),
        agent_mode=json.dumps(
            {
                "enabled": True,
                "strategy": "react",
                "tools": [
                    {"enabled": True, "tool_name": "old_tool", "provider_type": "api", "provider_id": "provider-id"}
                ]
                if tool_still_configured
                else [],
            }
        ),
    )
    app = make_app(app_model_config_id=config.id, mode=AppMode.AGENT_CHAT)
    source = ConversationFromSource.API if end_user else ConversationFromSource.CONSOLE
    conversation = make_conversation(
        mode=AppMode.AGENT_CHAT,
        from_source=source,
        from_account_id=None if end_user else account.id,
        from_end_user_id="end-user-1" if end_user else None,
    )
    message = make_message(
        from_source=source,
        from_account_id=None if end_user else account.id,
        from_end_user_id="end-user-1" if end_user else None,
        inputs={},
        query="Question",
        message=[],
        answer="Answer",
        provider_response_latency=0.1,
        answer_tokens=1,
        message_tokens=1,
        created_at=_NOW,
    )
    thought = MessageAgentThought(
        message_id=message.id,
        position=1,
        created_by_role=CreatorUserRole.END_USER if end_user else CreatorUserRole.ACCOUNT,
        created_by="end-user-1" if end_user else account.id,
        tool="old_tool",
        tool_meta_str=json.dumps({"old_tool": {"tool_config": {}}}),
        tool_input="{}",
        observation="{}",
        thought="historical thought",
        tokens=1,
    )
    session.add_all([account, config, app, conversation, message, thought])
    if end_user:
        session.add(make_end_user(app_id=app.id, name="Visitor"))
    session.commit()
    session.expire_all()
    return app


@pytest.mark.parametrize("tool_still_configured", [False, True])
@pytest.mark.parametrize("end_user", [False, True])
def test_legacy_tool_log_without_provider_metadata_uses_configured_tool_or_blank_icon(
    monkeypatch: pytest.MonkeyPatch, sqlite_session: Session, tool_still_configured: bool, end_user: bool
) -> None:
    app = _persist_log(sqlite_session, tool_still_configured=tool_still_configured, end_user=end_user)
    calls: list[dict[str, str]] = []

    def get_tool_icon(*, tenant_id: str, provider_type: str, provider_id: str) -> str:
        calls.append({"tenant_id": tenant_id, "provider_type": provider_type, "provider_id": provider_id})
        return "icon-url"

    monkeypatch.setattr(agent_service.ToolManager, "get_tool_icon", get_tool_icon)

    result = _read_log(app, "conversation-1", "message-1", sqlite_session)

    assert result["iterations"][0]["tool_calls"][0]["tool_icon"] == ("icon-url" if tool_still_configured else "")
    assert result["meta"]["executor"] == ("Visitor" if end_user else "Executor")
    assert result["meta"]["total_tokens"] == 2
    assert result["meta"]["iterations"] == 1
    expected_calls: list[dict[str, str]] = (
        [{"tenant_id": "tenant-1", "provider_type": "api", "provider_id": "provider-id"}]
        if tool_still_configured
        else []
    )
    assert calls == expected_calls


@pytest.mark.parametrize("legacy", [False, True])
def test_agent_logs_keep_each_call_result_and_fall_back_to_legacy_name_lookup(
    sqlite_session: Session, legacy: bool
) -> None:
    app = _persist_log(sqlite_session)
    thought = sqlite_session.scalars(select(MessageAgentThought)).one()
    thought.tool = "search;translate;search"
    first = {
        "tool_call_id": "one",
        "tool_name": "search",
        "input": {"query": ["python"]},
        "output": "timeout",
        "meta": {"error": "timeout", "time_cost": 3, "tool_config": None},
    }
    middle = {
        "tool_call_id": "two",
        "tool_name": "translate",
        "input": {"text": "hello"},
        "output": "你好",
        "meta": {"time_cost": 2},
    }
    last = {
        "tool_call_id": "three",
        "tool_name": "search",
        "input": {"query": ["JS"]},
        "output": "found",
        "meta": {"time_cost": 1, "tool_parameters": {"limit": 5}},
    }
    thought.tool_input = json.dumps({"search": last["input"], "translate": middle["input"]})
    thought.observation = json.dumps({"search": last["output"], "translate": middle["output"]})
    thought.tool_meta_str = json.dumps({"search": last["meta"], "translate": middle["meta"]})
    if not legacy:
        thought.tool_process_data = json.dumps({"fc_tool_calls_v1": [first, middle, last]})
    sqlite_session.commit()
    sqlite_session.expire_all()

    result = _read_log(app, "conversation-1", "message-1", sqlite_session)

    (iteration,) = result["iterations"]
    assert iteration["tool_raw"] == {"inputs": thought.tool_input, "outputs": thought.observation}
    calls = iteration["tool_calls"]
    assert [call["tool_name"] for call in calls] == ["search", "translate", "search"]
    expected = [last if legacy else first, middle, last]
    assert [call["tool_input"] for call in calls] == [record["input"] for record in expected]
    assert [call["tool_output"] for call in calls] == [record["output"] for record in expected]
    assert [call["status"] for call in calls] == ["success" if legacy else "error", "success", "success"]
    assert [call["error"] for call in calls] == [None if legacy else "timeout", None, None]
    assert [call["time_cost"] for call in calls] == [1 if legacy else 3, 2, 1]
    assert [call["tool_parameters"] for call in calls] == [{"limit": 5} if legacy else {}, {}, {"limit": 5}]


@pytest.mark.parametrize(("tenant", "app_id"), [("foreign", "app-1"), ("tenant-1", "foreign")])
def test_log_does_not_disclose_a_foreign_visitor(sqlite_session: Session, tenant: str, app_id: str) -> None:
    """A stale owner reference must not expose another workspace or App's visitor name."""
    app = _persist_log(sqlite_session)
    conversation = sqlite_session.get(Conversation, "conversation-1")
    assert conversation is not None
    conversation.from_end_user_id = "end-user-1"
    sqlite_session.add(make_end_user(tenant_id=tenant, app_id=app_id, name="Private"))
    sqlite_session.commit()
    result = _read_log(app, "conversation-1", "message-1", sqlite_session)
    assert result["meta"]["executor"] == "Unknown"


@pytest.mark.parametrize("missing", ["conversation", "message"])
def test_agent_logs_reject_missing_records(sqlite_session: Session, missing: str) -> None:
    app = _persist_log(sqlite_session)
    conversation_id = "missing" if missing == "conversation" else "conversation-1"
    message_id = "missing" if missing == "message" else "message-1"

    with pytest.raises(
        ValueError, match="Conversation not found" if missing == "conversation" else "Message not found"
    ):
        _read_log(app, conversation_id, message_id, sqlite_session)


@pytest.mark.parametrize("foreign", ["conversation", "message"])
def test_agent_logs_reject_records_outside_the_requested_owner_chain(sqlite_session: Session, foreign: str) -> None:
    app = _persist_log(sqlite_session)
    other_app = make_app(app_id="other-app")
    other_conversation = make_conversation(
        conversation_id="other-conversation", app_id=other_app.id, from_source=ConversationFromSource.CONSOLE
    )
    sqlite_session.add_all([other_app, other_conversation])
    message = sqlite_session.get(Message, "message-1")
    assert message is not None
    message.app_id = other_app.id
    if foreign == "conversation":
        conversation = sqlite_session.get(Conversation, "conversation-1")
        assert conversation is not None
        conversation.app_id = other_app.id
    else:
        message.conversation_id = other_conversation.id
    sqlite_session.commit()
    sqlite_session.expire_all()

    with pytest.raises(
        ValueError, match="Conversation not found" if foreign == "conversation" else "Message not found"
    ):
        _read_log(app, "conversation-1", "message-1", sqlite_session)


def test_agent_logs_read_only_the_messages_thoughts_in_position_order(sqlite_session: Session) -> None:
    app = _persist_log(sqlite_session)
    other_message = make_message(
        message_id="other-message",
        query="Other",
        message=[],
        answer="Other",
        from_source=ConversationFromSource.CONSOLE,
    )
    sqlite_session.add(other_message)
    for message_id, position, text in [
        ("message-1", 3, "last"),
        (other_message.id, 0, "foreign"),
        ("message-1", 2, "middle"),
    ]:
        sqlite_session.add(
            MessageAgentThought(
                message_id=message_id,
                position=position,
                created_by_role=CreatorUserRole.ACCOUNT,
                created_by="account-1",
                thought=text,
            )
        )
    sqlite_session.commit()
    sqlite_session.expire_all()

    result = _read_log(app, "conversation-1", "message-1", sqlite_session)

    assert [iteration["thought"] for iteration in result["iterations"]] == ["historical thought", "middle", "last"]
    assert result["meta"]["iterations"] == 3


def test_icons_resolve_after_log_read_and_use_the_admitted_timezone(
    sqlite_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A provider must see a completed read. The requesting account determines the timezone, not the executor."""
    app = _persist_log(sqlite_session, tool_still_configured=True)
    sqlite_session.add(make_account(account_id="viewer", email="viewer@example.com", timezone="Asia/Shanghai"))
    sqlite_session.commit()
    factory = sessionmaker(sqlite_session.get_bind())
    reads: set[Session] = set()

    @event.listens_for(factory, "after_begin")
    def remember_session(session: Session, *_args: object) -> None:
        reads.add(session)

    def icon(*, tenant_id: str, provider_type: str, provider_id: str) -> str:
        assert (tenant_id, provider_type, provider_id) == ("tenant-1", "api", "provider-id")
        assert len(reads) == 1
        assert not any(session.in_transaction() for session in reads)
        return "checked"

    monkeypatch.setattr(agent_service.ToolManager, "get_tool_icon", icon)
    logs = ClassicAgentLogs(reader=ConsoleAppRepository(session_factory=factory), tools=agent_service.AgentService)
    context = RequestContext("request", None, "viewer", app.tenant_id)
    scope = AppRequestContext(tenant_id=app.tenant_id, app_id=app.id)
    result = logs.get(context, scope, conversation_id="conversation-1", message_id="message-1")
    assert result["iterations"][0]["tool_calls"][0]["tool_icon"] == "checked"
    assert result["meta"]["start_time"] == "2026-01-01T08:00:00+08:00"
    assert result["meta"]["executor"] == "Executor"
