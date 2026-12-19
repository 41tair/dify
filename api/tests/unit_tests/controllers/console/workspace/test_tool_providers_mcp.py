"""Unit tests for MCP workspace tool provider controller session boundaries."""

from __future__ import annotations

import json
from inspect import unwrap
from types import TracebackType

import pytest
from flask import Flask
from sqlalchemy.orm import Session, sessionmaker

from adapters import mcp_providers
from clients.mcp.error import MCPAuthError, MCPError, MCPRefreshTokenError
from clients.mcp.provider import MCPProviderEntity
from controllers.console.workspace.tool_providers import (
    MCPAuthPayload,
    MCPAuthResponse,
    MCPProviderCreatePayload,
    MCPProviderDeletePayload,
    MCPProviderUpdatePayload,
    SimpleResultResponse,
    ToolMCPAuthApi,
    ToolMCPCallbackApi,
    ToolMCPDetailApi,
    ToolMCPListAllApi,
    ToolMCPUpdateApi,
    ToolProviderApiEntityResponse,
    ToolProviderListResponse,
    ToolProviderMCPApi,
)
from enums import DeploymentEdition
from models.account import Account
from models.tools import MCPToolProvider
from runtime_contracts.mcp.provider import (
    AuthAction,
    AuthActionType,
    AuthResult,
    IdentityMode,
    OAuthCallbackState,
    ReconnectResult,
)
from runtime_contracts.mcp.types import OAuthClientInformation, OAuthTokens, Tool
from tests.helpers.unit.config_override import config_overrides_context
from tests.helpers.unit.controllers.mcp_providers import (
    CONTEXT,
    PROVIDER_ID,
    SERVER_URL,
    TENANT_ID,
    USER_ID,
    persist_provider,
)

pytestmark = pytest.mark.usefixtures("mcp_provider_app")


def _persist_account(sqlite_session_factory: sessionmaker[Session]) -> Account:
    account = Account(name="Workspace Owner", email="owner@example.com")
    account.id = USER_ID
    with sqlite_session_factory.begin() as session:
        session.add(account)
    return account


class _SuccessfulMCPClient:
    def __init__(
        self,
        *,
        server_url: str,
        headers: dict[str, str],
        timeout: float | None,
        sse_read_timeout: float | None,
    ) -> None:
        self.server_url = server_url
        self.headers = headers
        self.timeout = timeout
        self.sse_read_timeout = sse_read_timeout

    def __enter__(self) -> _SuccessfulMCPClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None


class _FailingMCPClient:
    def __init__(self, error: BaseException) -> None:
        self._error = error
        self.calls: list[tuple[str, dict[str, str], float | None, float | None]] = []

    def __call__(
        self,
        *,
        server_url: str,
        headers: dict[str, str],
        timeout: float | None,
        sse_read_timeout: float | None,
    ) -> _FailingMCPClient:
        self.calls.append((server_url, headers, timeout, sse_read_timeout))
        return self

    def __enter__(self) -> _FailingMCPClient:
        raise self._error

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None


def test_tool_provider_mcp_put_updates_provider_in_two_short_sessions(
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    persist_provider(sqlite_session_factory)

    api = ToolProviderMCPApi()
    payload = MCPProviderUpdatePayload(
        provider_id=PROVIDER_ID,
        server_url=SERVER_URL,
        name="Updated Docs MCP",
        icon="icon",
        icon_type="emoji",
        icon_background="#FFFFFF",
        server_identifier="docs_mcp_v2",
    )

    raw_response = unwrap(api.put)(api, payload, CONTEXT)
    response = SimpleResultResponse.model_validate(raw_response)

    assert response.result == "success"
    with sqlite_session_factory() as verify_session:
        updated = verify_session.get(MCPToolProvider, PROVIDER_ID)
    assert updated is not None
    assert updated.name == "Updated Docs MCP"
    assert updated.server_identifier == "docs_mcp_v2"
    assert updated.to_entity().decrypt_server_url() == SERVER_URL


def test_tool_provider_mcp_delete_commits_removal_in_scoped_transaction(
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    persist_provider(sqlite_session_factory)
    api = ToolProviderMCPApi()
    payload = MCPProviderDeletePayload(provider_id=PROVIDER_ID)

    raw_response = unwrap(api.delete)(api, payload, CONTEXT)
    response = SimpleResultResponse.model_validate(raw_response)

    assert response.result == "success"
    with sqlite_session_factory() as verify_session:
        assert verify_session.get(MCPToolProvider, PROVIDER_ID) is None


def test_tool_mcp_detail_get_reads_provider_in_scoped_transaction(
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    _persist_account(sqlite_session_factory)
    persist_provider(sqlite_session_factory)
    api = ToolMCPDetailApi()

    raw_response = unwrap(api.get)(api, CONTEXT, PROVIDER_ID)
    response = ToolProviderApiEntityResponse.model_validate(raw_response)

    assert response.id == PROVIDER_ID
    assert response.name == "Docs MCP"
    assert response.author == "Workspace Owner"


def test_tool_mcp_detail_get_falls_back_to_anonymous_without_global_session(
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    persist_provider(sqlite_session_factory)
    api = ToolMCPDetailApi()

    raw_response = unwrap(api.get)(api, CONTEXT, PROVIDER_ID)
    response = ToolProviderApiEntityResponse.model_validate(raw_response)

    assert response.id == PROVIDER_ID
    assert response.author == "Anonymous"


def test_tool_mcp_list_all_get_reads_providers_in_scoped_transaction(
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    _persist_account(sqlite_session_factory)
    persist_provider(sqlite_session_factory)
    api = ToolMCPListAllApi()

    raw_response = unwrap(api.get)(api, CONTEXT)
    response = ToolProviderListResponse.model_validate(raw_response)

    assert [item.id for item in response.root] == [PROVIDER_ID]
    assert response.root[0].author == "Workspace Owner"


def test_tool_mcp_update_get_refreshes_and_persists_tools(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    _persist_account(sqlite_session_factory)
    persist_provider(sqlite_session_factory, authed=True)

    discovered = [Tool(name="search_docs", description="Search documentation", inputSchema={"type": "object"})]
    calls: list[tuple[str, dict[str, str], str]] = []

    def discover(provider: MCPProviderEntity) -> list[Tool]:
        calls.append((provider.decrypt_server_url(), provider.decrypt_headers(), provider.id))
        return discovered

    monkeypatch.setattr(mcp_providers.MCPRemote, "tools", staticmethod(discover))
    api = ToolMCPUpdateApi()

    raw_response = unwrap(api.get)(api, CONTEXT, PROVIDER_ID)
    response = ToolProviderApiEntityResponse.model_validate(raw_response)

    assert response.id == PROVIDER_ID
    assert [tool.name for tool in response.tools] == ["search_docs"]
    assert calls == [(SERVER_URL, {}, PROVIDER_ID)]
    with sqlite_session_factory() as verify_session:
        persisted = verify_session.get(MCPToolProvider, PROVIDER_ID)
    assert persisted is not None
    assert json.loads(persisted.tools)[0]["name"] == "search_docs"


def test_tool_mcp_auth_post_marks_provider_authed_when_client_connects(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    persist_provider(sqlite_session_factory, authed=False)

    monkeypatch.setattr(mcp_providers, "MCPClient", _SuccessfulMCPClient)
    api = ToolMCPAuthApi()
    raw_response = unwrap(api.post)(api, MCPAuthPayload(provider_id=PROVIDER_ID), CONTEXT)
    response = MCPAuthResponse.model_validate(raw_response)

    assert response.result == "success"
    with sqlite_session_factory() as verify_session:
        persisted = verify_session.get(MCPToolProvider, PROVIDER_ID)
    assert persisted is not None
    assert persisted.authed is True


def test_tool_mcp_auth_post_executes_oauth_actions_on_auth_error(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    persist_provider(sqlite_session_factory, authed=False)
    failing_client = _FailingMCPClient(MCPAuthError("auth required"))

    def _fake_auth(
        provider: MCPProviderEntity,
        authorization_code: str | None = None,
        *,
        resource_metadata_url: str | None = None,
        scope_hint: str | None = None,
    ) -> AuthResult:
        assert provider.id == PROVIDER_ID
        assert authorization_code is None
        assert resource_metadata_url is None
        assert scope_hint is None
        return AuthResult(
            actions=[
                AuthAction(
                    action_type=AuthActionType.SAVE_TOKENS,
                    data={"access_token": "tok-123"},
                    provider_id=PROVIDER_ID,
                    tenant_id=TENANT_ID,
                )
            ],
            response={"result": "success"},
        )

    monkeypatch.setattr(mcp_providers, "MCPClient", failing_client)
    monkeypatch.setattr(mcp_providers, "auth", _fake_auth)
    api = ToolMCPAuthApi()
    raw_response = unwrap(api.post)(api, MCPAuthPayload(provider_id=PROVIDER_ID), CONTEXT)
    response = MCPAuthResponse.model_validate(raw_response)

    assert response.result == "success"
    assert failing_client.calls[0][0] == SERVER_URL
    with sqlite_session_factory() as verify_session:
        persisted = verify_session.get(MCPToolProvider, PROVIDER_ID)
    assert persisted is not None
    assert persisted.authed is True
    assert persisted.to_entity().decrypt_credentials()["access_token"] == "tok-123"


def test_tool_mcp_auth_post_clears_credentials_on_refresh_token_error(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    persist_provider(
        sqlite_session_factory,
        authed=True,
        credentials={"access_token": "stale-token"},
    )

    def _fail_refresh(
        provider: MCPProviderEntity,
        authorization_code: str | None = None,
        *,
        resource_metadata_url: str | None = None,
        scope_hint: str | None = None,
    ) -> AuthResult:
        assert provider.id == PROVIDER_ID
        assert authorization_code is None
        assert resource_metadata_url is None
        assert scope_hint is None
        raise MCPRefreshTokenError("refresh expired")

    monkeypatch.setattr(mcp_providers, "MCPClient", _FailingMCPClient(MCPAuthError("expired")))
    monkeypatch.setattr(mcp_providers, "auth", _fail_refresh)
    api = ToolMCPAuthApi()
    with pytest.raises(ValueError, match="Failed to refresh token"):
        unwrap(api.post)(api, MCPAuthPayload(provider_id=PROVIDER_ID), CONTEXT)

    with sqlite_session_factory() as verify_session:
        persisted = verify_session.get(MCPToolProvider, PROVIDER_ID)
    assert persisted is not None
    assert persisted.authed is False
    assert persisted.credentials == {}


def test_tool_mcp_auth_post_clears_credentials_on_connection_error(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    persist_provider(
        sqlite_session_factory,
        authed=True,
        credentials={"access_token": "stale-token"},
    )

    monkeypatch.setattr(mcp_providers, "MCPClient", _FailingMCPClient(MCPError("connection refused")))
    api = ToolMCPAuthApi()
    with pytest.raises(ValueError, match="Failed to connect to MCP server"):
        unwrap(api.post)(api, MCPAuthPayload(provider_id=PROVIDER_ID), CONTEXT)

    with sqlite_session_factory() as verify_session:
        persisted = verify_session.get(MCPToolProvider, PROVIDER_ID)
    assert persisted is not None
    assert persisted.authed is False
    assert persisted.credentials == {}


@pytest.mark.parametrize("changed_server", [False, True])
def test_tool_mcp_callback_get_exchanges_code_then_persists_tokens(
    changed_server: bool,
    monkeypatch: pytest.MonkeyPatch,
    mcp_provider_app: Flask,
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    persist_provider(sqlite_session_factory, server_url="https://new.example.com" if changed_server else SERVER_URL)

    def _fake_handle_callback(state_key: str, authorization_code: str) -> tuple[OAuthCallbackState, OAuthTokens]:
        assert state_key == "state-xyz"
        assert authorization_code == "code-123"
        state = OAuthCallbackState(
            provider_id=PROVIDER_ID,
            tenant_id=TENANT_ID,
            server_url=SERVER_URL,
            client_information=OAuthClientInformation(client_id="client-1"),
            code_verifier="verifier-1",
            redirect_uri="https://console.example.com/oauth-callback",
        )
        tokens = OAuthTokens(access_token="oauth-access-token", token_type="Bearer")
        return state, tokens

    monkeypatch.setattr(mcp_providers, "handle_callback", _fake_handle_callback)
    api = ToolMCPCallbackApi()
    with mcp_provider_app.test_request_context("/mcp/oauth/callback?code=code-123&state=state-xyz"):
        if changed_server:
            with pytest.raises(ValueError, match="connection settings changed"):
                api.get()
            with sqlite_session_factory() as session:
                row = session.get(MCPToolProvider, PROVIDER_ID)
                assert row is not None
                assert not row.authed
                assert row.credentials == {}
            return
        response = api.get()

    assert response.status_code == 302
    assert response.location is not None
    assert response.location.endswith("/oauth-callback")
    with sqlite_session_factory() as verify_session:
        persisted = verify_session.get(MCPToolProvider, PROVIDER_ID)
    assert persisted is not None
    assert persisted.authed is True
    assert persisted.to_entity().decrypt_credentials()["access_token"] == "oauth-access-token"


@pytest.mark.parametrize(
    ("edition", "requested", "expected"),
    [
        (DeploymentEdition.ENTERPRISE, None, IdentityMode.IDP_TOKEN),
        (DeploymentEdition.ENTERPRISE, IdentityMode.OFF, IdentityMode.OFF),
        (DeploymentEdition.COMMUNITY, None, IdentityMode.OFF),
        (DeploymentEdition.COMMUNITY, IdentityMode.IDP_TOKEN, IdentityMode.OFF),
    ],
)
def test_console_updates_apply_identity_policy(
    sqlite_session_factory: sessionmaker[Session],
    edition: DeploymentEdition,
    requested: IdentityMode | None,
    expected: IdentityMode,
) -> None:
    provider = persist_provider(sqlite_session_factory)
    with sqlite_session_factory.begin() as session:
        session.merge(provider).identity_mode = IdentityMode.IDP_TOKEN
    payload = MCPProviderUpdatePayload(
        provider_id=PROVIDER_ID,
        server_url=SERVER_URL,
        name="Docs MCP",
        icon="test",
        icon_type="emoji",
        server_identifier="docs_mcp",
        identity_mode=requested,
    )
    api = ToolProviderMCPApi()
    with config_overrides_context(DEPLOYMENT_EDITION=edition):
        unwrap(api.put)(api, payload, CONTEXT)
    with sqlite_session_factory() as session:
        saved = session.get(MCPToolProvider, PROVIDER_ID)
        assert saved is not None
        assert saved.identity_mode == expected


def test_console_creation_survives_unreachable_server(monkeypatch: pytest.MonkeyPatch) -> None:
    def unavailable(**kwargs: object) -> ReconnectResult:
        assert kwargs["server_url"] == SERVER_URL
        raise ValueError("offline")

    monkeypatch.setattr(mcp_providers.MCPRemote, "reconnect", staticmethod(unavailable))
    payload = MCPProviderCreatePayload(
        server_url=SERVER_URL,
        name="Docs MCP",
        icon="test",
        icon_type="emoji",
        server_identifier="docs_mcp",
        identity_mode=IdentityMode.IDP_TOKEN,
    )
    api = ToolProviderMCPApi()
    with config_overrides_context(DEPLOYMENT_EDITION=DeploymentEdition.ENTERPRISE):
        saved = ToolProviderApiEntityResponse.model_validate(unwrap(api.post)(api, payload, CONTEXT))
    assert saved.identity_mode == IdentityMode.IDP_TOKEN
    assert not saved.is_team_authorization


def test_callback_failure_leaves_saved_credentials(
    monkeypatch: pytest.MonkeyPatch, mcp_provider_app: Flask, sqlite_session_factory: sessionmaker[Session]
) -> None:
    persist_provider(sqlite_session_factory, authed=True, credentials={"access_token": "old"})

    def fail(state: str, code: str) -> tuple[OAuthCallbackState, OAuthTokens]:
        assert (state, code) == ("bad", "code")
        raise ValueError("Invalid state")

    monkeypatch.setattr(mcp_providers, "handle_callback", fail)
    with (
        mcp_provider_app.test_request_context("/mcp/oauth/callback?code=code&state=bad"),
        pytest.raises(ValueError, match="Invalid state"),
    ):
        ToolMCPCallbackApi().get()
    with sqlite_session_factory() as session:
        saved = session.get(MCPToolProvider, PROVIDER_ID)
        assert saved is not None
        assert saved.to_entity().decrypt_credentials()["access_token"] == "old"


def test_console_url_change_sends_replacement_value_and_keeps_it_out_of_the_response(
    sqlite_session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    from core.helper import encrypter

    provider = persist_provider(sqlite_session_factory)
    with sqlite_session_factory.begin() as session:
        session.merge(provider).encrypted_headers = json.dumps(
            {"X-Token": encrypter.encrypt_token(TENANT_ID, "old-value")}
        )

    seen: list[dict[str, str]] = []

    def reconnect(*, headers: dict[str, str], **_kwargs: object) -> ReconnectResult:
        seen.append(headers)
        return ReconnectResult(authed=True, tools="[]", encrypted_credentials="{}")

    monkeypatch.setattr(mcp_providers.MCPRemote, "reconnect", staticmethod(reconnect))
    payload = MCPProviderUpdatePayload(
        provider_id=PROVIDER_ID,
        server_url="https://other.example.com/new",
        name="Docs MCP",
        icon="icon",
        icon_type="emoji",
        server_identifier="docs_mcp",
        headers={"X-Token": "new-value"},
    )
    api = ToolProviderMCPApi()
    assert unwrap(api.put)(api, payload, CONTEXT) == {"result": "success"}
    assert seen == [{"X-Token": "new-value"}]
    with sqlite_session_factory() as session:
        saved = session.get(MCPToolProvider, PROVIDER_ID)
        assert saved is not None
        assert saved.to_entity().decrypt_headers() == seen[0]


@pytest.mark.parametrize("failed", [False, True])
def test_probe_cannot_overwrite_replaced_credentials(
    monkeypatch: pytest.MonkeyPatch, sqlite_session_factory: sessionmaker[Session], failed: bool
) -> None:
    """Concurrent credential rotation survives both a failed probe and a successful probe of old settings."""
    persist_provider(sqlite_session_factory, credentials={"access_token": "previous"})

    def rotate(provider: MCPProviderEntity, code: str | None) -> None:
        assert code is None
        with sqlite_session_factory.begin() as session:
            saved = session.get(MCPToolProvider, provider.id)
            assert saved is not None
            saved.encrypted_credentials = json.dumps({"access_token": "replacement"})
        if failed:
            raise mcp_providers.AuthorizationFailedError("disconnected")

    monkeypatch.setattr(mcp_providers.MCPRemote, "authorize", staticmethod(rotate))
    api = ToolMCPAuthApi()
    with pytest.raises(ValueError, match="connection settings changed|disconnected"):
        unwrap(api.post)(api, MCPAuthPayload(provider_id=PROVIDER_ID), CONTEXT)
    with sqlite_session_factory() as session:
        saved = session.get(MCPToolProvider, PROVIDER_ID)
        assert saved is not None
        assert not saved.authed
        assert saved.credentials == {"access_token": "replacement"}
