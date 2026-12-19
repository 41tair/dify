"""Session creation must preserve process startup and independent bind semantics."""

import pytest
from sqlalchemy import Engine, literal, select
from sqlalchemy.exc import UnboundExecutionError
from sqlalchemy.orm import Session, sessionmaker

from libs import session_factory


def test_unconfigured_factory_rejects_access(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both entry points fail explicitly before configuration."""
    monkeypatch.setattr(session_factory, "_session_maker", None)
    with pytest.raises(RuntimeError, match="Session factory not configured"):
        session_factory.get_session_maker()
    with pytest.raises(RuntimeError, match="Session factory not configured"):
        session_factory.create_session()


def test_reconfiguration_only_affects_new_sessions(sqlite_engine: Engine) -> None:
    """Startup defaults to retained state, and replacing the maker cannot mutate existing sessions."""
    session_factory.configure_session_factory(sqlite_engine)
    original = session_factory.get_session_maker()
    with session_factory.create_session() as first:
        assert first.get_bind() is sqlite_engine
        assert not first.expire_on_commit
        assert not first.in_transaction()
        session_factory.configure_session_factory(sqlite_engine, expire_on_commit=True)
        assert session_factory.get_session_maker() is not original
        with session_factory.create_session() as second:
            assert second is not first
            assert second.get_bind() is sqlite_engine
            assert second.expire_on_commit
            assert not first.expire_on_commit


@pytest.mark.parametrize("expire", [True, False])
def test_stream_maker_uses_the_injected_session_after_close(
    sqlite_engine: Engine, unbound_session_factory: sessionmaker[Session], expire: bool
) -> None:
    """Even with an unbound global factory, a stream can read using the original engine and expiration setting."""
    with Session(sqlite_engine, expire_on_commit=expire) as source:
        maker = session_factory.sessionmaker_for(source)
        assert not source.in_transaction()
    assert session_factory.get_session_maker() is unbound_session_factory
    with maker() as reader:
        assert reader.get_bind() is sqlite_engine
        assert reader.expire_on_commit is expire
        assert reader.scalar(select(literal(1))) == 1


def test_unbound_source_does_not_fall_back_to_process_maker(unbound_session: Session) -> None:
    """An unbound injected session has no independent bind to inherit."""
    with pytest.raises(UnboundExecutionError):
        session_factory.sessionmaker_for(unbound_session)
