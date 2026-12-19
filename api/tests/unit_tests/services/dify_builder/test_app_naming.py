"""Builder uses the admitted tenant and reads the current App name on demand."""

import pytest
from sqlalchemy.orm import Session, sessionmaker

from domain.dify_builder.models import Actor
from models.model import AppMode
from services.dify_builder import app_naming
from tests.helpers.unit.model_factories import make_app


def test_current_app_name_is_scoped_to_the_admitted_workspace(sqlite_session_factory: sessionmaker[Session]) -> None:
    actor = Actor(account_id="account", tenant_id="tenant-1")
    with sqlite_session_factory.begin() as session:
        session.add(make_app(app_id="app-1", tenant_id="tenant-1", mode=AppMode.WORKFLOW, name="Refund approval"))
        session.add(make_app(app_id="app-2", tenant_id="other", mode=AppMode.WORKFLOW, name="Other app"))
    assert app_naming.current_app_name("app-1", actor, sessions=sqlite_session_factory) == "Refund approval"
    assert app_naming.current_app_name("app-2", actor, sessions=sqlite_session_factory) == ""
    assert app_naming.current_app_name("gone", actor, sessions=sqlite_session_factory) == ""


def test_current_app_name_swallows_a_failing_read(
    sqlite_session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    def unavailable(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("unavailable")

    monkeypatch.setattr(app_naming, "_load_app", unavailable)
    actor = Actor(account_id="account", tenant_id="tenant-1")
    assert app_naming.current_app_name("app-1", actor, sessions=sqlite_session_factory) == ""
