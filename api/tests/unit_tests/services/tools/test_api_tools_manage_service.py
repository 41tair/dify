import json
from typing import override
from unittest.mock import Mock, patch

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session, sessionmaker

from adapters.tools.api_runtime import read_api_tool_provider
from adapters.tools.api_tool import ApiTool
from core.helper.provider_cache import NoOpProviderCredentialCache
from enums.tool import ApiProviderSchemaType
from extensions.application_services.tools import build_api_tools, build_tool_providers
from models.tools import ApiToolProvider, ToolLabelBinding
from services.tools.api_contracts import ApiToolProviderNotFoundError
from services.tools.api_tools_manage_service import ApiProviderMissingError
from tests.helpers.unit.model_factories import make_account


def test_get_api_tool_provider_remote_schema_uses_ssrf_proxy_get(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema = """
    {
        "openapi": "3.0.0",
        "info": {"title": "Demo API", "version": "1.0.0"},
        "servers": [{"url": "https://api.example.com"}],
        "paths": {}
    }
    """
    url = "https://example.com/openapi.json"
    expected_headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko)"
        " Chrome/120.0.0.0 Safari/537.36 Edg/120.0.0.0",
        "Accept": "*/*",
    }
    mock_get = Mock(return_value=Mock(status_code=200, text=schema))

    monkeypatch.setattr("adapters.tools.api_runtime.ssrf_proxy.get", mock_get)

    result = build_api_tools(sessionmaker()).get_api_tool_provider_remote_schema("user-1", "tenant-1", url)

    assert result == {"schema": schema}
    mock_get.assert_called_once_with(url, headers=expected_headers, timeout=10)
    mock_get.return_value.close.assert_called_once_with()


_SCHEMA = json.dumps(
    {
        "openapi": "3.0.0",
        "info": {"title": "Example", "version": "1.0", "description": "Demo provider"},
        "servers": [
            {"url": "https://dev.example.org", "env": "dev"},
            {"url": "https://prod.example.org", "env": "prod"},
        ],
        "paths": {
            "/lookup": {
                "get": {"operationId": "lookup", "summary": "Lookup", "responses": {"200": {"description": "ok"}}}
            }
        },
    }
)
_ICON = {"background": "#252525", "content": "🌤"}


def test_mixed_catalog_shares_default_readers_without_leaking_the_request_environment() -> None:
    providers = build_tool_providers(sessionmaker())
    default = providers.api(None)
    prod = providers.api("prod")
    assert prod._providers is default._providers
    assert providers.catalog._api_tools is default
    assert providers.catalog._workflow_tools is providers.workflow
    assert prod.parser_api_schema(_SCHEMA)["parameters_schema"][0]["server_url"] == "https://prod.example.org/lookup"
    assert default.parser_api_schema(_SCHEMA)["parameters_schema"][0]["server_url"] == "https://dev.example.org/lookup"
    assert providers.api(None) is default


def test_provider_lifecycle_scopes_reads_restores_secrets_and_releases_sessions(
    sqlite_session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    factory = sessionmaker(bind=sqlite_session_factory.kw["bind"], expire_on_commit=False)
    with factory.begin() as session:
        session.add(make_account(account_id="author", name="Alice"))
    active: set[Session] = set()
    evicted: list[str] = []

    class Cache(NoOpProviderCredentialCache):
        def __init__(self, *, provider_identity: str, **_kwargs: object) -> None:
            self.name = provider_identity

        @override
        def delete(self) -> None:
            assert not active
            evicted.append(self.name)

    monkeypatch.setattr("adapters.tools.api_runtime.SingletonProviderCredentialsCache", Cache)

    @event.listens_for(factory, "after_begin")
    def begin(session: Session, *_args: object) -> None:
        active.add(session)

    @event.listens_for(factory, "after_transaction_end")
    def finish(session: Session, *_args: object) -> None:
        if not session.in_transaction():
            active.discard(session)

    def encrypt(_tenant: str, value: str) -> str:
        assert not active
        return "encrypted-" + value

    monkeypatch.setattr("core.helper.encrypter.encrypt_token", encrypt)
    monkeypatch.setattr("core.helper.encrypter.decrypt_token", lambda _tenant, value: value.removeprefix("encrypted-"))
    monkeypatch.setattr(
        "core.tools.utils.encryption.SingletonProviderCredentialsCache", lambda **_kwargs: NoOpProviderCredentialCache()
    )
    tools = build_api_tools(factory, "prod")
    credentials = {"auth_type": "api_key_header", "api_key_value": "secret"}
    schema_type = ApiProviderSchemaType.OPENAPI
    tools.create_api_tool_provider(
        "author", "team", " weather ", _ICON, credentials, schema_type, _SCHEMA, "", "", ["search", "search", "unknown"]
    )
    with pytest.raises(ValueError, match="already exists"):
        tools.create_api_tool_provider(
            "author", "team", "weather", _ICON, credentials, schema_type, _SCHEMA, "", "", []
        )
    detail = tools.get_api_tool_provider("reader", "team", "weather")
    assert detail["credentials"]["api_key_value"] == "******"
    assert detail["labels"] == ["search"]
    assert detail["tools"][0].server_url == "https://prod.example.org/lookup"
    assert tools.list_api_tool_provider_tools("reader", "team", "weather")[0].name == "lookup"
    [metadata] = tools.catalog_entries("team")
    assert metadata.tools == []
    assert metadata.masked_credentials == {}
    assert metadata.author == "Alice"
    [summary] = tools.list_api_tools("team")
    assert summary.author == "Alice"
    assert summary.labels == ["search"]
    assert summary.tools[0].name == "lookup"
    assert tools.list_api_tools("other") == []
    with pytest.raises(ApiProviderMissingError):
        tools.get_api_tool_provider("reader", "other", "weather")
    with pytest.raises(ApiProviderMissingError):
        tools.delete_api_tool_provider("reader", "other", "weather")
    with pytest.raises(ApiToolProviderNotFoundError):
        tools.update_api_tool_provider(
            "reader", "other", "new", "weather", _ICON, credentials, schema_type, _SCHEMA, None, "", []
        )
    tools.update_api_tool_provider(
        "reader", "team", "new", "weather", _ICON, dict(detail["credentials"]), schema_type, _SCHEMA, None, "", []
    )
    with factory() as session:
        row = session.scalar(select(ApiToolProvider))
        assert row is not None
        assert row.user_id == "author"
        assert row.credentials["api_key_value"] == "encrypted-secret"
        exported = read_api_tool_provider("new", "team", mask=False, session=session)
        assert exported["credentials"] == credentials
        assert exported["labels"] == []

    def preview(*_args: object, **_kwargs: object) -> str:
        assert not active
        return "ok"

    monkeypatch.setattr(ApiTool, "validate_credentials", preview)
    assert tools.test_api_tool_preview("team", "new", "lookup", {"auth_type": "none"}, {}, schema_type, _SCHEMA) == {
        "result": "ok"
    }
    assert tools.delete_api_tool_provider("reader", "team", "new") == {"result": "success"}
    assert tools.list_api_tools("team") == []
    assert not active
    assert evicted == ["weather", "new"]


def test_label_write_failure_rolls_back_provider(sqlite_session_factory: sessionmaker[Session]) -> None:
    tools = build_api_tools(sqlite_session_factory)
    with (
        patch("repositories.tools.api_tool_providers.replace_tool_labels", side_effect=ValueError("label failure")),
        pytest.raises(ValueError, match="label failure"),
    ):
        tools.create_api_tool_provider(
            "user", "team", "example", _ICON, {"auth_type": "none"}, ApiProviderSchemaType.OPENAPI, _SCHEMA, "", "", []
        )
    assert tools.list_api_tools("team") == []


@pytest.mark.parametrize(
    ("auth_type", "fields"),
    [
        ("api_key_header", ["api_key_header", "api_key_value", "api_key_header_prefix"]),
        ("api_key", ["api_key_header", "api_key_value", "api_key_header_prefix"]),
        ("api_key_query", ["api_key_query_param", "api_key_value"]),
        ("unknown", []),
    ],
)
def test_stored_api_controller_accepts_legacy_credentials(
    sqlite_session_factory: sessionmaker[Session], auth_type: str, fields: list[str]
) -> None:
    from adapters.tools.api_runtime import ApiToolRuntime
    from repositories.tools.api_tool_providers import ApiToolProviderRepository

    with sqlite_session_factory.begin() as session:
        session.add(make_account(account_id="author", name="Alice"))
        session.add(
            ApiToolProvider(
                name="legacy",
                icon="{}",
                schema=_SCHEMA,
                schema_type_str=ApiProviderSchemaType.OPENAPI,
                user_id="author",
                tenant_id="team",
                description="",
                tools_str="[]",
                credentials_str=json.dumps({"auth_type": auth_type}),
            )
        )
    provider = ApiToolProviderRepository(sqlite_session_factory).get("team", "legacy")
    assert provider is not None
    controller = ApiToolRuntime(sqlite_session_factory, None).stored_controller(provider)
    assert controller.entity.identity.author == "Alice"
    assert [field.name for field in controller.entity.credentials_schema] == ["auth_type", *fields]


def test_preview_never_caches_request_credentials(
    sqlite_session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Preview uses explicit values or the stored key for the same operation, never a submitted cache entry."""

    class Cache(NoOpProviderCredentialCache):
        @override
        def set(self, config: dict[str, object]) -> None:
            assert config
            raise AssertionError("Preview must not write credentials to a shared cache")

    monkeypatch.setattr("core.tools.utils.encryption.SingletonProviderCredentialsCache", lambda **_kwargs: Cache())
    monkeypatch.setattr("core.helper.encrypter.encrypt_token", lambda _tenant, value: "sealed-" + value)
    monkeypatch.setattr("core.helper.encrypter.decrypt_token", lambda _tenant, value: value.removeprefix("sealed-"))
    observed = []

    def preview(_self: ApiTool, credentials: dict[str, object], _parameters: object) -> str:
        observed.append(credentials["api_key_value"])
        return "ok"

    monkeypatch.setattr(ApiTool, "validate_credentials", preview)
    tools = build_api_tools(sqlite_session_factory)
    stored = {"auth_type": "api_key_header", "api_key_value": "secret"}
    supplied = {**stored, "api_key_value": "manual"}
    masked = {**stored, "api_key_value": "******"}
    kind = ApiProviderSchemaType.OPENAPI
    tools.create_api_tool_provider("user", "team", "weather", _ICON, stored, kind, _SCHEMA, "", "", [])
    for name, values in [("", supplied), ("weather", supplied), ("weather", masked)]:
        assert tools.test_api_tool_preview("team", name, "lookup", values, {}, kind, _SCHEMA) == {"result": "ok"}
    changed = _SCHEMA.replace("https://dev.example.org", "https://other.example.org")
    assert "error" in tools.test_api_tool_preview("team", "weather", "lookup", masked, {}, kind, changed)
    assert observed == ["manual", "manual", "secret"]
    assert masked["api_key_value"] == "******"


def test_delete_removes_scoped_tool_labels(
    sqlite_session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A committed delete must remove label bindings belonging to the removed API provider only."""
    tools = build_api_tools(sqlite_session_factory)
    monkeypatch.setattr(
        "adapters.tools.api_runtime.SingletonProviderCredentialsCache", lambda **_kw: NoOpProviderCredentialCache()
    )
    for tenant in ("team", "other"):
        tools.create_api_tool_provider(
            "user",
            tenant,
            "weather",
            _ICON,
            {"auth_type": "none"},
            ApiProviderSchemaType.OPENAPI,
            _SCHEMA,
            "",
            "",
            ["search"],
        )
    tools.delete_api_tool_provider("user", "team", "weather")
    with sqlite_session_factory() as session:
        retained = session.scalars(select(ApiToolProvider)).one()
        assert retained.tenant_id == "other"
        assert session.scalars(select(ToolLabelBinding.tool_id)).all() == [retained.id]


def test_stale_provider_update_does_not_revert_rotation(sqlite_session_factory: sessionmaker[Session]) -> None:
    """A later rotation invalidates an update prepared with the old row, including its label changes."""
    from dataclasses import replace

    from repositories.tools.api_tool_providers import ApiToolProviderRepository

    tools = build_api_tools(sqlite_session_factory)
    tools.create_api_tool_provider(
        "user",
        "team",
        "weather",
        _ICON,
        {"auth_type": "none"},
        ApiProviderSchemaType.OPENAPI,
        _SCHEMA,
        "",
        "",
        ["search"],
    )
    repo = ApiToolProviderRepository(sqlite_session_factory)
    initial = repo.get("team", "weather")
    assert initial is not None
    rotated = replace(initial, credentials_str=json.dumps({"auth_type": "api_key_header", "api_key_value": "rotated"}))
    repo.save(rotated, original=initial)
    with pytest.raises(ValueError, match="credentials changed"):
        repo.save(replace(initial, labels=()), original=initial)
    assert repo.get("team", "weather") == rotated
