"""Exercise first-message naming with independent SQL sessions and an in-memory cache."""

from dataclasses import dataclass, field, replace
from uuid import uuid4

import pytest
from flask import Flask
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from adapters.conversation import background, naming
from enums.app import AppMode
from models.enums import ConversationFromSource
from models.model import App, Conversation
from services.entities.conversation_entities import FirstMessageNameTarget
from tests.helpers.unit.model_factories import make_app, make_conversation


@dataclass
class _TitleCache:
    cached: bytes | None = None
    reads: list[str] = field(default_factory=list)
    writes: list[tuple[str, int, str]] = field(default_factory=list)

    def get(self, key: str) -> bytes | None:
        self.reads.append(key)
        return self.cached

    def setex(self, key: str, ttl: int, value: str) -> None:
        self.writes.append((key, ttl, value))


@pytest.fixture
def target(sqlite_session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch) -> FirstMessageNameTarget:
    target = FirstMessageNameTarget(
        tenant_id=str(uuid4()), app_id=str(uuid4()), conversation_id=str(uuid4()), web_end_user_id=None
    )
    with sqlite_session_factory.begin() as session:
        session.add(make_app(app_id=target.app_id, tenant_id=target.tenant_id))
        session.add(
            make_conversation(
                conversation_id=target.conversation_id,
                app_id=target.app_id,
                name="Original",
                mode=AppMode.CHAT,
                from_source=ConversationFromSource.API,
            )
        )
    monkeypatch.setattr(background.session_factory, "create_session", sqlite_session_factory)
    return target


@pytest.mark.parametrize(
    "reason", ["missing", "workspace", "app", "completion", "deleted_app", "deleted_conversation", "changed_owner"]
)
def test_unavailable_target_does_not_read_cache(
    target: FirstMessageNameTarget,
    sqlite_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    reason: str,
) -> None:
    cache = _TitleCache(cached=b"cached")
    monkeypatch.setattr(background, "redis_client", cache)
    if reason in {"completion", "deleted_conversation"}:
        with sqlite_session_factory.begin() as session:
            conversation = session.get(Conversation, target.conversation_id)
            assert conversation is not None
            if reason == "completion":
                conversation.mode = AppMode.COMPLETION
            else:
                conversation.is_deleted = True
    elif reason == "deleted_app":
        with sqlite_session_factory.begin() as session:
            app = session.get(App, target.app_id)
            assert app is not None
            session.delete(app)
    elif reason == "changed_owner":
        target = replace(target, web_end_user_id=str(uuid4()))
    elif reason == "workspace":
        target = replace(target, tenant_id=str(uuid4()))
    elif reason == "app":
        target = replace(target, app_id=str(uuid4()))
    else:
        target = replace(target, conversation_id=str(uuid4()))
    background.name_first_message(
        flask_app=Flask(__name__), target=target, query="hello", message_id=None, trace_scope=None
    )
    assert not cache.reads


@pytest.mark.parametrize("case", ["hit", "miss", "failed"])
def test_initial_title_is_committed_after_provider_or_cache_access(
    target: FirstMessageNameTarget,
    sqlite_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    cache = _TitleCache(cached=b"cached" if case == "hit" else None)
    monkeypatch.setattr(background, "redis_client", cache)
    query = "q" * 60
    calls = []

    def generate(
        tenant_id: str, original_query: str, conversation_id: str, *, message_id: str | None, trace_scope: object
    ) -> str:
        calls.append((tenant_id, original_query, conversation_id, message_id, trace_scope))
        if case == "failed":
            raise RuntimeError("provider unavailable")
        return "generated"

    monkeypatch.setattr(naming, "generate_conversation_name", generate)
    background.name_first_message(
        flask_app=Flask(__name__), target=target, query=query, message_id="message", trace_scope=None
    )
    expected = {"hit": "cached", "miss": "generated", "failed": query[:47] + "..."}[case]
    assert calls == ([] if case == "hit" else [(target.tenant_id, query, target.conversation_id, "message", None)])
    assert len(cache.reads) == 1
    assert cache.writes == ([(cache.reads[0], 3600, "generated")] if case == "miss" else [])
    with sqlite_session_factory() as session:
        assert session.scalar(select(Conversation.name).where(Conversation.id == target.conversation_id)) == expected


@pytest.mark.parametrize("change", ["rename", "delete"])
def test_late_provider_result_preserves_concurrent_change(
    target: FirstMessageNameTarget,
    sqlite_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    """A user can change the conversation while a provider computes its first title."""
    monkeypatch.setattr(background, "redis_client", _TitleCache())

    def generate(*_args: object, **_kwargs: object) -> str:
        with sqlite_session_factory.begin() as writer:
            conversation = writer.get(Conversation, target.conversation_id)
            assert conversation is not None
            if change == "rename":
                conversation.name = "User title"
            else:
                conversation.is_deleted = True
        return "Late title"

    monkeypatch.setattr(naming, "generate_conversation_name", generate)
    background.name_first_message(
        flask_app=Flask(__name__), target=target, query="hello", message_id=None, trace_scope=None
    )
    with sqlite_session_factory() as session:
        row = session.get(Conversation, target.conversation_id)
        assert row is not None
        assert row.is_deleted == (change == "delete")
        assert row.name == ("User title" if change == "rename" else "Original")
