"""OpenAPI MCP management uses detached admissions and scoped persistence across remote calls."""

import json
from collections.abc import Callable, Iterator

import pytest
from pydantic import ValidationError
from sqlalchemy import Engine, event, select
from sqlalchemy.orm import Session, sessionmaker
from werkzeug.exceptions import BadRequest

from adapters.mcp_providers import MCPRemote
from clients.mcp.error import MCPError
from clients.mcp.provider import MCPProviderEntity
from controllers.openapi._errors import ProviderNotFound
from controllers.openapi._models import McpProviderPayload, McpProviderResponse
from controllers.openapi.mcp_providers import McpProviderApi, McpProviderRefreshApi, McpProvidersApi
from core.helper import encrypter
from models.tools import MCPToolProvider
from runtime_contracts.mcp.provider import IdentityMode, ReconnectResult, ServerUrlValidationResult
from runtime_contracts.mcp.types import Tool
from tests.helpers.unit.controllers.mcp_providers import (
    CONTEXT,
    PROVIDER_ID,
    SERVER_URL,
    TENANT_ID,
    USER_ID,
    persist_provider,
)

pytestmark = pytest.mark.usefixtures("mcp_provider_app")


def _handler(view: Callable[..., object]) -> Callable[..., object]:
    handler = vars(view).get("__handler__")
    assert callable(handler)
    return handler


@pytest.fixture
def active_transactions(sqlite_engine: Engine) -> Iterator[list[object]]:
    active: list[object] = []

    def begin(conn: object) -> None:
        active.append(conn)

    def finish(conn: object) -> None:
        active.remove(conn)

    event.listen(sqlite_engine, "begin", begin)
    event.listen(sqlite_engine, "commit", finish)
    event.listen(sqlite_engine, "rollback", finish)
    try:
        yield active
    finally:
        event.remove(sqlite_engine, "begin", begin)
        event.remove(sqlite_engine, "commit", finish)
        event.remove(sqlite_engine, "rollback", finish)


def _body() -> McpProviderPayload:
    return McpProviderPayload(
        server_url=SERVER_URL,
        name="Docs MCP",
        icon="test",
        icon_type="emoji",
        server_identifier="docs_mcp",
        headers={"X-Secret": "secret-token"},
    )


@pytest.mark.parametrize("provider_id", ["broken", PROVIDER_ID])
def test_unknown_and_cross_workspace_targets_are_hidden(
    sqlite_session_factory: sessionmaker[Session], provider_id: str
) -> None:
    persist_provider(sqlite_session_factory)
    foreign = CONTEXT._replace(active_workspace_id="foreign")
    api = McpProviderApi()
    for method in (api.get, api.delete):
        with pytest.raises(ProviderNotFound):
            _handler(method)(api, foreign, "foreign", provider_id)
    with sqlite_session_factory() as session:
        assert session.get(MCPToolProvider, PROVIDER_ID) is not None


def test_create_commits_before_discovery_and_masks_headers(
    monkeypatch: pytest.MonkeyPatch, sqlite_session_factory: sessionmaker[Session], active_transactions: list[object]
) -> None:
    seen: list[str] = []

    def reconnect(**kwargs: object) -> ReconnectResult:
        if not active_transactions and kwargs["headers"] == {"X-Secret": "secret-token"}:
            seen.append("closed")
        return ReconnectResult(authed=True, tools="[]", encrypted_credentials="{}")

    monkeypatch.setattr(MCPRemote, "reconnect", staticmethod(reconnect))
    api = McpProvidersApi()
    result = _handler(api.post)(api, CONTEXT, TENANT_ID, body=_body())
    assert isinstance(result, tuple)
    saved, status = result
    assert status == 201
    assert isinstance(saved, McpProviderResponse)
    assert saved.identity_mode == "off"
    assert saved.is_team_authorization
    assert saved.masked_headers == {"X-Secret": "se********en"}
    assert seen == ["closed"]
    with sqlite_session_factory() as session:
        row = session.get(MCPToolProvider, saved.id)
        assert row is not None
        assert row.user_id == USER_ID
    with pytest.raises(BadRequest, match="already exists"):
        _handler(api.post)(api, CONTEXT, TENANT_ID, body=_body())


def test_update_validates_outside_transaction_preserving_mode(
    monkeypatch: pytest.MonkeyPatch, sqlite_session_factory: sessionmaker[Session], active_transactions: list[object]
) -> None:
    provider = persist_provider(sqlite_session_factory)
    with sqlite_session_factory.begin() as session:
        session.merge(provider).identity_mode = IdentityMode.IDP_TOKEN

    def validate(**kwargs: object) -> ServerUrlValidationResult:
        assert kwargs["tenant_id"] == TENANT_ID
        assert not active_transactions
        return ServerUrlValidationResult(needs_validation=False)

    monkeypatch.setattr(MCPRemote, "validate_server_url_standalone", staticmethod(validate))
    api = McpProviderApi()
    saved = _handler(api.put)(api, CONTEXT, TENANT_ID, PROVIDER_ID, body=_body())
    assert isinstance(saved, McpProviderResponse)
    assert saved.identity_mode == IdentityMode.IDP_TOKEN


@pytest.mark.parametrize("authed", [False, True])
def test_refresh_needs_authorization_and_releases_transaction(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_session_factory: sessionmaker[Session],
    active_transactions: list[object],
    authed: bool,
) -> None:
    persist_provider(sqlite_session_factory, authed=authed)

    def tools(provider: MCPProviderEntity) -> list[Tool]:
        assert not active_transactions
        assert provider.authed
        return [Tool(name="fetch_url", inputSchema={})]

    monkeypatch.setattr(MCPRemote, "tools", staticmethod(tools))
    api = McpProviderRefreshApi()
    if authed:
        saved = _handler(api.post)(api, CONTEXT, TENANT_ID, PROVIDER_ID)
        assert isinstance(saved, McpProviderResponse)
        assert saved.tools == ["fetch_url"]
    else:
        with pytest.raises(BadRequest, match="Please auth"):
            _handler(api.post)(api, CONTEXT, TENANT_ID, PROVIDER_ID)


def test_a_payload_rejects_extra_fields() -> None:
    with pytest.raises(ValidationError):
        McpProviderPayload.model_validate(
            {
                "server_url": "https://mcp.example.com/sse",
                "name": "fetch",
                "icon": "\U0001f310",
                "icon_type": "emoji",
                "server_identifier": "fetch",
                "identity_mode": "idp_token",
            }
        )


def test_openapi_does_not_normalize_an_alternate_provider_id(sqlite_session_factory: sessionmaker[Session]) -> None:
    persist_provider(sqlite_session_factory)
    api = McpProviderApi()
    with pytest.raises(ProviderNotFound):
        _handler(api.delete)(api, CONTEXT, TENANT_ID, PROVIDER_ID.upper())
    with sqlite_session_factory() as session:
        assert session.get(MCPToolProvider, PROVIDER_ID) is not None


def test_invalid_url_preserves_the_saved_provider(sqlite_session_factory: sessionmaker[Session]) -> None:
    persist_provider(sqlite_session_factory, authed=True)
    api = McpProviderApi()
    data = _body().model_copy(update={"server_url": "invalid", "name": "edited"})
    with pytest.raises(BadRequest, match="Server URL is not valid"):
        _handler(api.put)(api, CONTEXT, TENANT_ID, PROVIDER_ID, body=data)
    with sqlite_session_factory() as session:
        saved = session.get(MCPToolProvider, PROVIDER_ID)
        assert saved is not None
        assert saved.name == "Docs MCP"
        assert saved.authed
        assert saved.to_entity().decrypt_server_url() == SERVER_URL


def test_revoked_provider_cannot_be_reauthorized_by_an_inflight_refresh(
    sqlite_session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    persist_provider(sqlite_session_factory, authed=True)

    def revoke(provider: MCPProviderEntity) -> list[Tool]:
        with sqlite_session_factory.begin() as other_session:
            row = other_session.get(MCPToolProvider, provider.id)
            assert row is not None
            row.authed = False
        return [Tool(name="discarded", inputSchema={})]

    monkeypatch.setattr(MCPRemote, "tools", staticmethod(revoke))
    api = McpProviderRefreshApi()
    with pytest.raises(BadRequest, match="Please auth"):
        _handler(api.post)(api, CONTEXT, TENANT_ID, PROVIDER_ID)
    with sqlite_session_factory() as session:
        saved = session.get(MCPToolProvider, PROVIDER_ID)
        assert saved is not None
        assert not saved.authed
        assert not saved.tool_dict


@pytest.mark.parametrize("headers", [None, {}, {"X-New": "new-token"}, {"X-Keep": "ke******en", "X-New": "new-token"}])
def test_changed_url_uses_only_the_effective_replacement_headers(
    sqlite_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    active_transactions: list[object],
    headers: dict[str, str] | None,
) -> None:
    provider = persist_provider(sqlite_session_factory, credentials={"access_token": "oauth-token"})
    with sqlite_session_factory.begin() as session:
        session.merge(provider).encrypted_headers = json.dumps(
            {
                key: encrypter.encrypt_token(TENANT_ID, value)
                for key, value in {"X-Keep": "keep-token", "X-Removed": "removed-token"}.items()
            }
        )
    expected = dict(headers or {})
    if expected.get("X-Keep") == "ke******en":
        expected["X-Keep"] = "keep-token"
    seen: list[dict[str, str]] = []

    def reconnect(*, headers: dict[str, str], **_kwargs: object) -> ReconnectResult:
        assert not active_transactions
        seen.append(headers.copy())
        headers["X-Transport"] = "transient"
        return ReconnectResult(authed=True, tools="[]", encrypted_credentials="{}")

    monkeypatch.setattr(MCPRemote, "reconnect", staticmethod(reconnect))
    body = _body().model_copy(
        update={"server_url": SERVER_URL + "/v2", "headers": dict(headers) if headers is not None else None}
    )
    api = McpProviderApi()
    updated = _handler(api.put)(api, CONTEXT, TENANT_ID, PROVIDER_ID, body=body)
    assert isinstance(updated, McpProviderResponse)
    assert seen == [expected]
    assert body.headers == headers
    with sqlite_session_factory() as session:
        saved = session.get(MCPToolProvider, PROVIDER_ID)
        assert saved is not None
        assert saved.to_entity().decrypt_headers() == expected
        assert saved.to_entity().decrypt_server_url() == body.server_url
        assert not any(value in (saved.encrypted_headers or "") for value in expected.values())
    assert not any(
        value in updated.model_dump_json() for value in ("new-token", "keep-token", "removed-token", "oauth-token")
    )


def test_connection_error_does_not_echo_submitted_headers_or_change_provider(
    sqlite_session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    persist_provider(sqlite_session_factory, authed=True)

    def unavailable(**_kwargs: object) -> None:
        raise MCPError("Remote rejected secret-token")

    monkeypatch.setattr("adapters.mcp_providers.MCPClient", unavailable)
    body = _body().model_copy(
        update={"server_url": SERVER_URL + "/v2", "headers": {"Authorization": "Bearer secret-token"}}
    )
    api = McpProviderApi()
    with pytest.raises(BadRequest, match="Failed to re-connect") as error:
        _handler(api.put)(api, CONTEXT, TENANT_ID, PROVIDER_ID, body=body)
    assert "secret-token" not in str(error.value)
    with sqlite_session_factory() as session:
        row = session.get(MCPToolProvider, PROVIDER_ID)
        assert row is not None
        assert row.to_entity().decrypt_server_url() == SERVER_URL
        assert row.encrypted_headers is None
        assert row.authed


def test_inflight_discovery_cannot_restore_a_concurrently_replaced_header(
    sqlite_session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    persist_provider(sqlite_session_factory, authed=True)

    def rotate(**_kwargs: object) -> ReconnectResult:
        with sqlite_session_factory.begin() as session:
            row = session.get(MCPToolProvider, PROVIDER_ID)
            assert row is not None
            row.encrypted_headers = json.dumps({"X-Secret": encrypter.encrypt_token(TENANT_ID, "rotated-token")})
        return ReconnectResult(authed=True, tools="[]", encrypted_credentials="{}")

    monkeypatch.setattr(MCPRemote, "reconnect", staticmethod(rotate))
    body = _body().model_copy(update={"server_url": SERVER_URL + "/v2"})
    api = McpProviderApi()
    with pytest.raises(BadRequest, match="connection settings changed"):
        _handler(api.put)(api, CONTEXT, TENANT_ID, PROVIDER_ID, body=body)
    with sqlite_session_factory() as session:
        saved = session.get(MCPToolProvider, PROVIDER_ID)
        assert saved is not None
        assert saved.to_entity().decrypt_headers() == {"X-Secret": "rotated-token"}
        assert saved.to_entity().decrypt_server_url() == SERVER_URL


def test_a_mask_cannot_send_a_stored_header_to_a_different_server(
    sqlite_session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = persist_provider(sqlite_session_factory)
    with sqlite_session_factory.begin() as session:
        session.merge(provider).encrypted_headers = json.dumps(
            {"X-Key": encrypter.encrypt_token(TENANT_ID, "keep-token")}
        )

    def reject_call(**_kwargs: object) -> None:
        pytest.fail("a masked header must not be sent to another origin")

    monkeypatch.setattr(MCPRemote, "reconnect", staticmethod(reject_call))
    api = McpProviderApi()
    body = _body().model_copy(
        update={"server_url": "https://other.example.com/sse", "headers": {"X-Key": "ke******en"}}
    )
    with pytest.raises(BadRequest, match="changing server origin"):
        _handler(api.put)(api, CONTEXT, TENANT_ID, PROVIDER_ID, body=body)
    with sqlite_session_factory() as session:
        row = session.get(MCPToolProvider, PROVIDER_ID)
        assert row is not None
        assert row.to_entity().decrypt_server_url() == SERVER_URL
        assert row.to_entity().decrypt_headers() == {"X-Key": "keep-token"}


def test_initial_discovery_cannot_authorize_changed_headers(
    monkeypatch: pytest.MonkeyPatch, sqlite_session_factory: sessionmaker[Session]
) -> None:
    """When credentials change during discovery, a saved provider remains available but unauthorized."""

    def reconnect(**_kwargs: object) -> ReconnectResult:
        with sqlite_session_factory.begin() as session:
            row = session.scalars(select(MCPToolProvider)).one()
            row.encrypted_headers = None
        return ReconnectResult(authed=True, tools='[{"name":"stale"}]', encrypted_credentials="{}")

    monkeypatch.setattr(MCPRemote, "reconnect", staticmethod(reconnect))
    api = McpProvidersApi()
    result = _handler(api.post)(api, CONTEXT, TENANT_ID, body=_body())
    assert isinstance(result, tuple)
    assert result[1] == 201
    with sqlite_session_factory() as session:
        row = session.scalars(select(MCPToolProvider)).one()
        assert row.encrypted_headers is None
        assert not row.authed
        assert not row.tool_dict
