"""Tenant, fallback, and transaction invariants shared by plugin and Agent callers."""

import pytest
from sqlalchemy import Engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from models.enums import DEFAULT_END_USER_SESSION_ID
from models.model import EndUser
from repositories.plugin_end_user_repository import PluginEndUserRepository
from tests.helpers.unit.model_factories import make_end_user


@pytest.fixture
def users(sqlite_session_factory: sessionmaker[Session]) -> PluginEndUserRepository:
    return PluginEndUserRepository(sqlite_session_factory)


def test_uuid_prefers_primary_key_and_falls_back_in_current_tenant(
    sqlite_session: Session, users: PluginEndUserRepository
) -> None:
    key = "8f25e735-ddd2-47c5-8a14-46aada3593d9"
    sqlite_session.add_all(
        [
            make_end_user(end_user_id=key),
            make_end_user(end_user_id="fallback", session_id=key),
            make_end_user(end_user_id="other", tenant_id="tenant-2", session_id=key),
        ]
    )
    sqlite_session.commit()
    assert users.resolve_id("tenant-1", key) == key
    assert users.resolve_id("tenant-2", key) == "other"
    created = users.resolve("tenant-3", key)
    assert created.id != key
    assert created.tenant_id == "tenant-3"
    assert created.session_id == key
    assert users.resolve_id("tenant-3", key) == created.id
    assert users.find_signed_user(key) == users.resolve("tenant-1", key)
    assert users.find_signed_user("session-1") is None


def test_anonymous_session_is_shared(users: PluginEndUserRepository) -> None:
    created = users.resolve("tenant", None)
    assert created.anonymous
    assert created.session_id == DEFAULT_END_USER_SESSION_ID
    assert users.resolve("tenant", "") == users.resolve("tenant", DEFAULT_END_USER_SESSION_ID) == created


def test_service_actor_skips_uuid_lookup(
    sqlite_engine: Engine, users: PluginEndUserRepository, sqlite_session: Session
) -> None:
    sqlite_session.add(make_end_user(session_id="knowledge-fs"))
    sqlite_session.commit()
    statements: list[str] = []

    def record(_connection: object, _cursor: object, statement: str, *_args: object) -> None:
        statements.append(statement)

    event.listen(sqlite_engine, "before_cursor_execute", record)
    try:
        assert users.resolve_id("tenant-1", "knowledge-fs") == "end-user-1"
    finally:
        event.remove(sqlite_engine, "before_cursor_execute", record)

    assert not any("end_users.id =" in stmt for stmt in statements)


def test_failed_insert_is_rolled_back(
    sqlite_engine: Engine, users: PluginEndUserRepository, sqlite_session: Session
) -> None:
    def fail_insert(_connection: object, _cursor: object, statement: str, *_args: object) -> None:
        if "INSERT INTO end_users" in statement:
            raise RuntimeError("failed after write")

    event.listen(sqlite_engine, "after_cursor_execute", fail_insert)
    try:
        with pytest.raises(ValueError, match="user not found") as failure:
            users.resolve("tenant", "session")
    finally:
        event.remove(sqlite_engine, "after_cursor_execute", fail_insert)
    assert isinstance(failure.value.__cause__, RuntimeError)
    assert sqlite_session.scalar(select(EndUser)) is None
