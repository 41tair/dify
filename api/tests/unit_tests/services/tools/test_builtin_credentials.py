"""Exercise built-in credential policy with real short SQLite sessions and no plugin network."""

from collections.abc import Callable
from contextlib import nullcontext

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session, sessionmaker

from enums.credentials import CredentialType, PermissionEnum
from machinery.context import RequestContext
from models.tools import BuiltinToolProvider
from repositories.credentials.builtin_tools import BuiltinCredentialRepository
from repositories.credentials.query_repository import CredentialQueryRepository
from services.credentials.query import ToolRuntimeCredential
from services.tools.builtin_contracts import ApiKeyUnsupportedError, CredentialNotVisibleError, CredentialWriteError
from services.tools.builtin_credentials import BuiltinToolCredentials
from services.tools.builtin_tools_manage_service import BuiltinToolManageService

type State = tuple[BuiltinToolCredentials, BuiltinToolManageService, str]


@pytest.fixture
def state(sqlite_session: Session) -> State:
    factory = sessionmaker(bind=sqlite_session.get_bind(), expire_on_commit=False)
    queries = CredentialQueryRepository(session_factory=factory)
    from repositories.credentials.tool_oauth import ToolOAuthClientRepository

    provider = BuiltinToolManageService(queries, ToolOAuthClientRepository(factory))
    service = BuiltinToolCredentials(
        queries=queries, providers=provider, writer=BuiltinCredentialRepository(factory, lambda _: nullcontext())
    )
    with factory.begin() as session:
        saved = BuiltinToolProvider(
            name="private",
            tenant_id="tenant",
            provider="example",
            user_id="owner",
            encrypted_credentials='{"key":"first"}',
            visibility=PermissionEnum.ONLY_ME,
        )
        session.add(saved)
        session.flush()
        credential_id = saved.id
    return service, provider, credential_id


def test_rejects_stale_rotation_after_external_validation(
    state: State, sqlite_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, provider, credential_id = state
    events: list[str] = []
    engine = sqlite_session.get_bind()

    def begin(_connection: object) -> None:
        events.append("begin")

    def rollback(_connection: object) -> None:
        events.append("rollback")

    def prepare_update(
        stored: ToolRuntimeCredential, user_id: str, credentials: dict[str, object]
    ) -> tuple[str, Callable[[], None]]:
        assert user_id == "actor"
        assert stored.encrypted_credentials == '{"key":"first"}'
        assert credentials == {"key": "stale"}
        assert events == ["begin", "rollback"]
        with Session(engine) as other, other.begin():
            row = other.get(BuiltinToolProvider, stored.id)
            assert row
            row.encrypted_credentials = '{"key":"concurrent"}'
        return '{"key":"stale"}', lambda: events.append("invalidated")

    monkeypatch.setattr(provider, "prepare_update", prepare_update)
    event.listen(engine, "begin", begin)
    event.listen(engine, "rollback", rollback)
    try:
        with pytest.raises(CredentialWriteError, match="changed during validation"):
            service.update_builtin_tool_provider("actor", "tenant", "example", credential_id, {"key": "stale"})
    finally:
        event.remove(engine, "begin", begin)
        event.remove(engine, "rollback", rollback)
    assert "invalidated" not in events
    assert sqlite_session.scalar(select(BuiltinToolProvider.encrypted_credentials)) == '{"key":"concurrent"}'


def test_openapi_cannot_use_borrowed_private_credentials(state: State) -> None:
    service, _, credential_id = state
    ctx = RequestContext("request", None, "actor", "tenant")
    with pytest.raises(CredentialNotVisibleError):
        service.replace_api_key(ctx, "example", credential_id, {"key": "ignored"}, None)
    with pytest.raises(CredentialNotVisibleError):
        service.delete_visible(ctx, "example", credential_id)


def test_oauth_only_provider_rejects_api_keys_before_creation(state: State, monkeypatch: pytest.MonkeyPatch) -> None:
    service, provider, _ = state
    monkeypatch.setattr(provider, "supported_types", lambda *_: [CredentialType.OAUTH2])
    with pytest.raises(ApiKeyUnsupportedError):
        service.create_api_key(RequestContext("request", None, "actor", "tenant"), "example", {}, None)


def test_mutations_reject_another_provider_in_the_same_workspace(state: State, sqlite_session: Session) -> None:
    service, _, credential_id = state
    with pytest.raises(ValueError, match="not added provider"):
        service.update_builtin_tool_provider("actor", "tenant", "another", credential_id, name="renamed")
    with pytest.raises(ValueError, match="not added provider"):
        service.delete_builtin_tool_provider("tenant", "another", credential_id)
    with pytest.raises(ValueError, match="provider not found"):
        service.set_default_provider("tenant", "another", credential_id)
    saved = sqlite_session.get(BuiltinToolProvider, credential_id)
    assert saved
    assert saved.name == "private"
    assert not saved.is_default
