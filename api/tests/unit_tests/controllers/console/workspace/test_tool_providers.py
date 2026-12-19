from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import contextmanager
from inspect import unwrap
from types import ModuleType
from unittest.mock import MagicMock, patch
from uuid import NAMESPACE_URL, uuid5

import pytest
from flask import Flask, Response
from pydantic import ValidationError
from sqlalchemy.orm import Session
from werkzeug.exceptions import Forbidden, Unauthorized

from clients.plugin.oauth import OAuthHandler
from controllers.common.rbac import RBACPermission, Workspace
from controllers.console.error import UnauthorizedAndForceLogout
from controllers.console.workspace import tool_providers, workflow_tools
from controllers.console.workspace.error import AccountNotInitializedError
from controllers.console.workspace.tool_providers import (
    ApiToolProviderAddPayload,
    ApiToolProviderDeletePayload,
    ApiToolProviderUpdatePayload,
    BuiltinProviderDefaultCredentialPayload,
    BuiltinToolAddPayload,
    BuiltinToolCredentialDeletePayload,
    BuiltinToolProviderCreateResponse,
    BuiltinToolUpdatePayload,
    ToolApiListApi,
    ToolApiProviderAddApi,
    ToolApiProviderDeleteApi,
    ToolApiProviderGetApi,
    ToolApiProviderGetRemoteSchemaApi,
    ToolApiProviderListToolsApi,
    ToolApiProviderUpdateApi,
    ToolBuiltinListApi,
    ToolBuiltinProviderAddApi,
    ToolBuiltinProviderCredentialsSchemaApi,
    ToolBuiltinProviderDeleteApi,
    ToolBuiltinProviderGetCredentialInfoApi,
    ToolBuiltinProviderGetCredentialsApi,
    ToolBuiltinProviderGetOauthClientSchemaApi,
    ToolBuiltinProviderIconApi,
    ToolBuiltinProviderInfoApi,
    ToolBuiltinProviderListToolsApi,
    ToolBuiltinProviderSetDefaultApi,
    ToolBuiltinProviderUpdateApi,
    ToolLabelsApi,
    ToolOAuthCallback,
    ToolOAuthCustomClient,
    ToolOAuthCustomClientPayload,
    ToolPluginOAuthApi,
    ToolProviderListApi,
    is_valid_url,
)
from core.plugin.entities.plugin_daemon import PluginOAuthCredentialsResponse
from enums import DeploymentEdition
from enums.account import AccountStatus
from extensions.ext_application_services import ApplicationServices
from libs.helper import dump_response
from machinery.context import RequestContext
from models import Account, BuiltinToolProvider, Tenant, TenantAccountJoin
from models.account import TenantAccountRole
from models.enums import PermissionEnum
from runtime_contracts.i18n import I18nObject
from runtime_contracts.plugin.oauth import PluginOAuthAuthorizationUrlResponse
from runtime_contracts.tools.parameters import ToolParameter
from runtime_contracts.tools.providers import ToolProviderApiEntity as CoreToolProviderApiEntity
from services.plugin.dispatch_identity import PluginOAuthClientConfig
from services.plugin.oauth_service import OAuthProxyService
from services.system_feature_service import SystemFeatureService
from services.tools.api_tools_manage_service import ApiToolManageService
from services.tools.builtin_credentials import BuiltinToolCredentials
from services.tools.builtin_tools_manage_service import BuiltinToolManageService
from services.tools.tools_manage_service import ToolCommonService
from tests.helpers.unit.controllers.rbac_introspection import rbac_checks
from tests.helpers.unit.model_factories import make_tenant
from tests.helpers.unit.rbac_fakes import RBACDomain


def test_builtin_provider_create_response_requires_id_and_excludes_secrets() -> None:
    payload = {"result": "success", "id": "credential-1", "credentials": {"api_key": "private-secret"}}
    assert dump_response(BuiltinToolProviderCreateResponse, payload) == {"result": "success", "id": "credential-1"}
    schema = BuiltinToolProviderCreateResponse.model_json_schema(mode="serialization")
    assert "id" in schema["required"]
    assert schema["properties"]["id"]["type"] == "string"
    with pytest.raises(ValidationError):
        dump_response(BuiltinToolProviderCreateResponse, {"result": "success"})


_CONTEXT = RequestContext("request", None, "u", "t")


@pytest.fixture(autouse=True)
def _workspace_tools(
    monkeypatch: pytest.MonkeyPatch,
    config_overrides: Callable[..., None],
    application_service_graph: ApplicationServices,
) -> None:
    """Bind the existing tool operations to SQLite and keep the real account and permission checks."""
    config_overrides(DEPLOYMENT_EDITION=DeploymentEdition.CLOUD, LOGIN_DISABLED=True, RBAC_ENABLED=False)
    monkeypatch.setattr(tool_providers, "application_services", lambda: application_service_graph)


def empty_mapping() -> dict[str, object]:
    return {}


def empty_list() -> list[object]:
    return []


def emoji_icon() -> dict[str, str]:
    return {"content": "tool", "background": "#252525"}


def i18n(text: str) -> dict[str, str]:
    return {"en_US": text}


def tool_payload(name: str = "ping") -> dict[str, object]:
    return {
        "author": "langgenius",
        "name": name,
        "label": i18n(name.title()),
        "description": i18n(f"{name} description"),
        "parameters": [],
        "labels": ["utilities"],
        "output_schema": {},
    }


def provider_payload(
    *,
    provider_id: str = "provider-1",
    name: str = "provider",
    provider_type: str = "builtin",
    tools: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "id": provider_id,
        "author": "langgenius",
        "name": name,
        "description": i18n(f"{name} description"),
        "icon": emoji_icon(),
        "icon_dark": emoji_icon(),
        "label": i18n(name.title()),
        "type": provider_type,
        "masked_credentials": {"api_key": "[__HIDDEN__]"},
        "original_credentials": {"api_key": "sk-secret"},
        "is_team_authorization": False,
        "allow_delete": True,
        "plugin_id": "langgenius/provider",
        "plugin_unique_identifier": "langgenius/provider:1.0.0",
        "tools": tools or [tool_payload()],
        "labels": ["utilities"],
        "server_url": "",
        "updated_at": 1710000000,
        "server_identifier": "",
        "masked_headers": None,
        "original_headers": None,
        "authentication": None,
        "is_dynamic_registration": True,
        "configuration": None,
        "identity_mode": "off",
        "workflow_app_id": None,
    }


def provider_entity(
    *,
    provider_id: str = "provider-1",
    name: str = "provider",
    provider_type: str = "builtin",
    tools: list[dict[str, object]] | None = None,
) -> CoreToolProviderApiEntity:
    return CoreToolProviderApiEntity.model_validate(
        provider_payload(provider_id=provider_id, name=name, provider_type=provider_type, tools=tools)
    )


def credential_payload() -> dict[str, object]:
    return {
        "id": "credential-1",
        "name": "Default credential",
        "provider": "provider",
        "credential_type": "api-key",
        "is_default": True,
        "credentials": {"api_key": "masked"},
        "visibility": "all_team_members",
        "created_by": "user-1",
        "partial_member_list": [],
        "from_other_member": False,
    }


def provider_config_payload() -> dict[str, object]:
    return {"type": "secret-input", "name": "api_key", "required": True}


def api_tool_bundle_payload() -> dict[str, object]:
    return {
        "server_url": "https://api.example.com",
        "method": "get",
        "summary": "Ping",
        "operation_id": "ping",
        "parameters": [],
        "author": "langgenius",
        "icon": None,
        "openapi": {"operationId": "ping"},
        "output_schema": {},
    }


def api_provider_detail_payload() -> dict[str, object]:
    return {
        "schema_type": "openapi",
        "schema": "{}",
        "tools": [api_tool_bundle_payload()],
        "icon": emoji_icon(),
        "description": "API provider",
        "credentials": {},
        "privacy_policy": "",
        "custom_disclaimer": "",
        "labels": ["utilities"],
    }


def credential_info_payload() -> dict[str, object]:
    return {
        "supported_credential_types": ["api-key", "oauth2"],
        "is_oauth_custom_client_enabled": False,
        "credentials": [credential_payload()],
    }


def oauth_client_schema_payload() -> dict[str, object]:
    return {
        "schema": [provider_config_payload()],
        "is_oauth_custom_client_enabled": False,
        "is_system_oauth_params_exists": True,
        "client_params": {"client_id": "masked"},
        "redirect_uri": "https://console.example.com/oauth/callback",
    }


def tool_label_payload() -> dict[str, object]:
    return {
        "name": "utilities",
        "label": i18n("Utilities"),
        "icon": "wrench",
    }


class TestToolProviderApisCases:
    class TestUtils:
        def test_is_valid_url(self) -> None:
            assert is_valid_url("https://example.com")
            assert is_valid_url("http://example.com")
            assert not is_valid_url("")
            assert not is_valid_url("ftp://example.com")
            assert not is_valid_url("not-a-url")
            assert not is_valid_url(None)  # type: ignore[arg-type]

    class TestToolProviderListApi:
        def test_get_success(self, app: Flask) -> None:
            api = ToolProviderListApi()
            method = unwrap(api.get)

            with (
                app.test_request_context("/"),
                patch(
                    "services.tools.tools_manage_service.ToolCommonService.list_tool_providers",
                    return_value=[provider_entity(provider_id="p1").to_dict()],
                ),
            ):
                result = method(api, _CONTEXT._replace(active_workspace_id="t1"))

            assert result[0]["id"] == "p1"
            assert result[0]["team_credentials"] == {"api_key": "[__HIDDEN__]"}
            assert "masked_credentials" not in result[0]
            assert "original_credentials" not in result[0]
            assert result[0]["tools"][0]["name"] == "ping"

    class TestBuiltinProviderApis:
        def test_list_tools(self, app: Flask) -> None:
            api = ToolBuiltinProviderListToolsApi()
            method = unwrap(api.get)

            with (
                app.test_request_context("/"),
                patch(
                    "services.tools.builtin_tools_manage_service.BuiltinToolManageService.list_builtin_tool_provider_tools",
                    return_value=[tool_payload()],
                ),
            ):
                assert method(api, _CONTEXT._replace(active_workspace_id="t1"), "provider")[0]["name"] == "ping"

        def test_info(self, app: Flask) -> None:
            api = ToolBuiltinProviderInfoApi()
            method = unwrap(api.get)

            with (
                app.test_request_context("/"),
                patch(
                    "services.tools.builtin_tools_manage_service.BuiltinToolManageService.get_builtin_tool_provider_info",
                    return_value=provider_entity(),
                ),
            ):
                result = method(api, _CONTEXT._replace(active_workspace_id="t1"), "provider")

            assert result["id"] == "provider-1"
            assert result["team_credentials"] == {"api_key": "[__HIDDEN__]"}
            assert "masked_credentials" not in result
            assert "original_credentials" not in result

        def test_delete(self, app: Flask) -> None:
            api = ToolBuiltinProviderDeleteApi()
            method = unwrap(api.post)

            with (
                app.test_request_context("/", json={"credential_id": "cid"}),
                patch(
                    "services.tools.builtin_credentials.BuiltinToolCredentials.delete_builtin_tool_provider",
                    return_value={"result": "success"},
                ),
            ):
                req = BuiltinToolCredentialDeletePayload(credential_id="cid")
                assert method(api, req, _CONTEXT._replace(active_workspace_id="t1"), "provider")["result"] == "success"

        def test_add_invalid_type(self, app: Flask) -> None:
            api = ToolBuiltinProviderAddApi()
            method = unwrap(api.post)

            with (
                app.test_request_context("/", json={"credentials": empty_mapping(), "type": "invalid"}),
            ):
                with pytest.raises(ValueError, match="1 validation error for BuiltinToolAddPayload\\\ntype"):
                    method(
                        api,
                        BuiltinToolAddPayload(credentials=empty_mapping(), type="invalid"),
                        _CONTEXT,
                        "provider",
                    )

        def test_add_success(self, app: Flask) -> None:
            api = ToolBuiltinProviderAddApi()
            method = unwrap(api.post)

            payload = {"credentials": empty_mapping(), "type": "oauth2", "name": "n"}

            with (
                app.test_request_context("/", json=payload),
                patch(
                    "services.tools.builtin_credentials.BuiltinToolCredentials.add_builtin_tool_provider",
                    return_value={"result": "success", "id": "credential-1"},
                ),
            ):
                assert method(api, BuiltinToolAddPayload(**payload), _CONTEXT, "provider") == {
                    "result": "success",
                    "id": "credential-1",
                }

        def test_update(self, app: Flask) -> None:
            api = ToolBuiltinProviderUpdateApi()
            method = unwrap(api.post)

            payload = {"credential_id": "c1", "credentials": empty_mapping(), "name": "n"}

            with (
                app.test_request_context("/", json=payload),
                patch(
                    "services.tools.builtin_credentials.BuiltinToolCredentials.update_builtin_tool_provider",
                    return_value={"result": "success"},
                ),
            ):
                req = BuiltinToolUpdatePayload(**payload)
                assert method(api, req, _CONTEXT, "provider")["result"] == "success"

        def test_get_credentials(self, app: Flask) -> None:
            api = ToolBuiltinProviderGetCredentialsApi()
            method = unwrap(api.get)

            with (
                app.test_request_context("/"),
                patch(
                    "services.tools.builtin_credentials.BuiltinToolCredentials.get_builtin_tool_provider_credentials",
                    return_value=[credential_payload()],
                ) as get_credentials,
            ):
                assert method(api, _CONTEXT._replace(account_id="user-1"), "provider")[0]["id"] == "credential-1"
            assert get_credentials.call_args.kwargs["user_id"] == "user-1"

        def test_icon(self, app: Flask) -> None:
            api = ToolBuiltinProviderIconApi()

            with (
                app.test_request_context("/"),
                patch(
                    "services.tools.builtin_tools_manage_service.BuiltinToolManageService.get_builtin_tool_provider_icon",
                    return_value=(b"x", "image/png"),
                ),
            ):
                response = api.get(provider="provider")
                assert response.mimetype == "image/png"

        def test_credentials_schema(self, app: Flask) -> None:
            api = ToolBuiltinProviderCredentialsSchemaApi()
            method = unwrap(api.get)

            with (
                app.test_request_context("/"),
                patch(
                    "services.tools.builtin_tools_manage_service.BuiltinToolManageService.list_builtin_provider_credentials_schema",
                    return_value=[provider_config_payload()],
                ),
            ):
                assert method(api, _CONTEXT, "provider", "oauth2")[0]["name"] == "api_key"

        def test_set_default_credential(self, app: Flask) -> None:
            api = ToolBuiltinProviderSetDefaultApi()
            method = unwrap(api.post)

            with (
                app.test_request_context("/", json={"id": "c1"}),
                patch(
                    "services.tools.builtin_credentials.BuiltinToolCredentials.set_default_provider",
                    return_value={"result": "success"},
                ),
            ):
                req = BuiltinProviderDefaultCredentialPayload(id="c1")
                assert method(api, req, _CONTEXT, "provider")["result"] == "success"

        def test_get_credential_info(self, app: Flask) -> None:
            api = ToolBuiltinProviderGetCredentialInfoApi()
            method = unwrap(api.get)

            with (
                app.test_request_context("/"),
                patch(
                    "services.tools.builtin_credentials.BuiltinToolCredentials.get_builtin_tool_provider_credential_info",
                    return_value=credential_info_payload(),
                ) as get_info,
            ):
                assert method(api, _CONTEXT, "provider")["credentials"][0]["id"] == "credential-1"
            assert get_info.call_args.kwargs["user_id"] == "u"

        def test_get_oauth_client_schema(self, app: Flask) -> None:
            api = ToolBuiltinProviderGetOauthClientSchemaApi()
            method = unwrap(api.get)

            with (
                app.test_request_context("/"),
                patch(
                    "services.tools.builtin_tools_manage_service.BuiltinToolManageService.get_builtin_tool_provider_oauth_client_schema",
                    return_value=oauth_client_schema_payload(),
                ),
            ):
                assert method(api, _CONTEXT, "provider")["schema"][0]["name"] == "api_key"

    class TestApiProviderApis:
        def test_add(self, app: Flask) -> None:
            api = ToolApiProviderAddApi()
            method = unwrap(api.post)

            payload = {
                "credentials": empty_mapping(),
                "schema_type": "openapi",
                "schema": "{}",
                "provider": "p",
                "icon": emoji_icon(),
            }

            with (
                app.test_request_context("/", json=payload),
                patch(
                    "controllers.console.workspace.tool_providers.ApiToolManageService.create_api_tool_provider",
                    return_value={"result": "success"},
                ) as create_api_tool_provider,
            ):
                assert method(api, ApiToolProviderAddPayload(**payload), _CONTEXT) == {"result": "success"}

            create_api_tool_provider.assert_called_once()
            assert create_api_tool_provider.call_args.args[3] == emoji_icon()

        def test_remote_schema(self, app: Flask) -> None:
            api = ToolApiProviderGetRemoteSchemaApi()
            method = unwrap(api.get)
            openapi_schema = '{"openapi":"3.0.0","info":{"title":"Demo API","version":"1.0.0"},"paths":{}}'

            with (
                app.test_request_context("/?url=http://x.com"),
                patch(
                    "controllers.console.workspace.tool_providers.ApiToolManageService.get_api_tool_provider_remote_schema",
                    return_value={"schema": openapi_schema},
                ),
            ):
                assert method(api, _CONTEXT) == {"schema": openapi_schema}

        def test_list_tools(self, app: Flask) -> None:
            api = ToolApiProviderListToolsApi()
            method = unwrap(api.get)

            with (
                app.test_request_context("/?provider=p"),
                patch(
                    "controllers.console.workspace.tool_providers.ApiToolManageService.list_api_tool_provider_tools",
                    return_value=[tool_payload("api_ping")],
                ),
            ):
                assert method(api, _CONTEXT)[0]["name"] == "api_ping"

        def test_update(self, app: Flask) -> None:
            api = ToolApiProviderUpdateApi()
            method = unwrap(api.post)

            payload = {
                "credentials": empty_mapping(),
                "schema_type": "openapi",
                "schema": "{}",
                "provider": "p",
                "original_provider": "o",
                "icon": emoji_icon(),
                "privacy_policy": "",
                "custom_disclaimer": "",
            }

            with (
                app.test_request_context("/", json=payload),
                patch(
                    "controllers.console.workspace.tool_providers.ApiToolManageService.update_api_tool_provider",
                    return_value={"result": "success"},
                ) as update_api_tool_provider,
            ):
                assert method(api, ApiToolProviderUpdatePayload(**payload), _CONTEXT) == {"result": "success"}

            update_api_tool_provider.assert_called_once()
            assert update_api_tool_provider.call_args.args[4] == emoji_icon()

        def test_delete(self, app: Flask) -> None:
            api = ToolApiProviderDeleteApi()
            method = unwrap(api.post)

            with (
                app.test_request_context("/", json={"provider": "p"}),
                patch(
                    "controllers.console.workspace.tool_providers.ApiToolManageService.delete_api_tool_provider",
                    return_value={"result": "success"},
                ),
            ):
                req = ApiToolProviderDeletePayload(provider="p")
                assert method(api, req, _CONTEXT)["result"] == "success"

        def test_get(self, app: Flask) -> None:
            api = ToolApiProviderGetApi()
            method = unwrap(api.get)

            with (
                app.test_request_context("/?provider=p"),
                patch(
                    "controllers.console.workspace.tool_providers.ApiToolManageService.get_api_tool_provider",
                    return_value=api_provider_detail_payload(),
                ),
            ):
                assert method(api, _CONTEXT)["schema"] == "{}"

    class TestLists:
        def test_builtin_list(self, app: Flask) -> None:
            api = ToolBuiltinListApi()
            method = unwrap(api.get)

            with (
                app.test_request_context("/"),
                patch(
                    "services.tools.builtin_tools_manage_service.BuiltinToolManageService.list_builtin_tools",
                    return_value=[provider_entity(provider_id="builtin-1")],
                ),
            ):
                assert method(api, _CONTEXT)[0]["id"] == "builtin-1"

        def test_api_list(self, app: Flask) -> None:
            api = ToolApiListApi()
            method = unwrap(api.get)

            with (
                app.test_request_context("/"),
                patch(
                    "controllers.console.workspace.tool_providers.ApiToolManageService.list_api_tools",
                    return_value=[provider_entity(provider_id="api-1", provider_type="api")],
                ),
            ):
                assert method(api, _CONTEXT)[0]["id"] == "api-1"

    class TestLabels:
        def test_labels(self, app: Flask) -> None:
            api = ToolLabelsApi()
            method = unwrap(api.get)

            with (
                app.test_request_context("/"),
                patch(
                    "controllers.console.workspace.tool_providers.ToolLabelsService.list_tool_labels",
                    return_value=[tool_label_payload()],
                ),
            ):
                assert method(api, _CONTEXT)[0]["name"] == "utilities"

    class TestOAuth:
        def test_oauth_no_client(self, app: Flask) -> None:
            api = ToolPluginOAuthApi()
            method = unwrap(api.get)

            with (
                app.test_request_context("/"),
                patch(
                    "services.tools.builtin_tools_manage_service.BuiltinToolManageService.get_oauth_client",
                    return_value=None,
                ),
            ):
                with pytest.raises(Forbidden):
                    method(api, _CONTEXT, "provider")

        def test_oauth_callback_no_cookie(self, app: Flask) -> None:
            api = ToolOAuthCallback()

            with app.test_request_context("/"):
                with pytest.raises(Forbidden):
                    api.get(provider="provider")

    class TestOAuthCustomClient:
        def test_save_custom_client(self, app: Flask) -> None:
            api = ToolOAuthCustomClient()
            method = unwrap(api.post)

            with (
                app.test_request_context("/", json={"client_params": {"a": 1}}),
                patch(
                    "services.tools.builtin_tools_manage_service.BuiltinToolManageService.save_custom_oauth_client_params",
                    return_value={"result": "success"},
                ),
            ):
                req = ToolOAuthCustomClientPayload(client_params={"a": 1})
                assert method(api, req, _CONTEXT, "provider") == {"result": "success"}

        def test_get_custom_client(self, app: Flask) -> None:
            api = ToolOAuthCustomClient()
            method = unwrap(api.get)

            with (
                app.test_request_context("/"),
                patch(
                    "services.tools.builtin_tools_manage_service.BuiltinToolManageService.get_custom_oauth_client_params",
                    return_value={"client_id": "x"},
                ),
            ):
                assert method(api, _CONTEXT, "provider") == {"client_id": "x"}

        def test_delete_custom_client(self, app: Flask) -> None:
            api = ToolOAuthCustomClient()
            method = unwrap(api.delete)

            with (
                app.test_request_context("/"),
                patch(
                    "services.tools.builtin_tools_manage_service.BuiltinToolManageService.delete_custom_oauth_client_params",
                    return_value={"result": "success"},
                ),
            ):
                assert method(api, _CONTEXT, "provider") == {"result": "success"}


def _mock_account(user_id: str = "user-123") -> Account:
    user = Account(name="Test User", email=f"{user_id}@example.com")
    user.id = _stable_uuid(f"account:{user_id}")
    user.role = TenantAccountRole.NORMAL
    return user


def _stable_uuid(value: str) -> str:
    return str(uuid5(NAMESPACE_URL, value))


def _persist_workspace(session: Session, user: Account, tenant_name: str) -> Tenant:
    tenant = Tenant(name=tenant_name)
    tenant.id = _stable_uuid(f"tenant:{tenant_name}")
    membership = TenantAccountJoin(
        tenant_id=tenant.id,
        account_id=user.id,
        current=True,
        role=TenantAccountRole.NORMAL,
    )
    session.add_all([user, tenant, membership])
    session.commit()
    return tenant


def _provider_credential(
    *,
    tenant_id: str,
    user_id: str,
    credential_name: str,
    visibility: PermissionEnum = PermissionEnum.ALL_TEAM,
) -> BuiltinToolProvider:
    provider = BuiltinToolProvider(
        name=credential_name,
        tenant_id=tenant_id,
        user_id=user_id,
        provider="demo",
        encrypted_credentials='{"api_key": "sk-secret"}',
        visibility=visibility,
    )
    provider.id = _stable_uuid(f"credential:{tenant_id}:{credential_name}")
    return provider


@contextmanager
def _mock_credential_encryption() -> Generator[None]:
    encrypter = MagicMock()
    encrypter.decrypt.side_effect = lambda credentials: credentials
    encrypter.mask_plugin_credentials.return_value = {"api_key": "[__HIDDEN__]"}
    with (
        patch(
            "services.tools.builtin_tools_manage_service.ToolManager.get_builtin_provider",
            return_value=MagicMock(),
        ),
        patch.object(
            BuiltinToolManageService,
            "create_tool_encrypter",
            return_value=(encrypter, MagicMock()),
        ),
    ):
        yield


def _set_current_account(monkeypatch: pytest.MonkeyPatch, user: Account, tenant_id: str) -> None:
    """Use the actual account resolver with a known workspace and role."""
    user._current_tenant = make_tenant(tenant_id=tenant_id)
    monkeypatch.setattr("libs.login.current_user", user)


def _i18n(text: str) -> dict[str, str]:
    return {"en_US": text, "zh_Hans": text, "pt_BR": text, "ja_JP": text}


def _tool_response(controller_module: ModuleType, name: str = "tool-a") -> tuple[dict[str, object], dict[str, object]]:
    expected: dict[str, object] = {
        "author": "Dify",
        "name": name,
        "label": _i18n(name),
        "description": _i18n(f"{name} description"),
        "parameters": [],
        "labels": [],
        "output_schema": {},
    }
    tool = controller_module.ToolApiEntity.model_validate(expected)
    return tool.model_dump(mode="json"), expected


def _provider_entity_response(
    controller_module: ModuleType, name: str = "provider", provider_type: str = "builtin"
) -> tuple[CoreToolProviderApiEntity, dict[str, object]]:
    service_payload: dict[str, object] = {
        "id": f"{name}-id",
        "author": "Dify",
        "name": name,
        "description": _i18n(f"{name} description"),
        "icon": "tool.svg",
        "icon_dark": "",
        "label": _i18n(name),
        "type": provider_type,
        "masked_credentials": {"api_key": "[__HIDDEN__]"},
        "original_credentials": {"api_key": "sk-secret"},
        "is_team_authorization": False,
        "allow_delete": True,
        "plugin_id": "",
        "plugin_unique_identifier": "",
        "tools": [],
        "labels": [],
        "server_url": "",
        "updated_at": 1,
        "server_identifier": "",
        "masked_headers": None,
        "original_headers": None,
        "authentication": None,
        "is_dynamic_registration": True,
        "configuration": None,
        "identity_mode": "off",
        "workflow_app_id": None,
    }
    provider = CoreToolProviderApiEntity.model_validate(service_payload)
    return provider, provider.to_dict()


def _provider_list_item(
    controller_module: ModuleType, name: str = "provider", provider_type: str = "builtin"
) -> tuple[dict[str, object], dict[str, object]]:
    service_payload: dict[str, object] = {
        "id": f"{name}-id",
        "author": "Dify",
        "name": name,
        "description": _i18n(f"{name} description"),
        "icon": "tool.svg",
        "icon_dark": "",
        "label": _i18n(name),
        "type": provider_type,
        "team_credentials": {"api_key": "[__HIDDEN__]"},
        "is_team_authorization": False,
        "allow_delete": True,
        "plugin_id": "",
        "plugin_unique_identifier": "",
        "tools": [],
        "labels": [],
    }
    expected: dict[str, object] = {
        **service_payload,
    }
    provider = controller_module.ToolProviderApiEntityResponse.model_validate(expected)
    return service_payload, provider.model_dump(mode="json", exclude_unset=True)


def _provider_config_response(controller_module: ModuleType) -> tuple[dict[str, object], dict[str, object]]:
    expected: dict[str, object] = {
        "type": "secret-input",
        "name": "api_key",
        "scope": None,
        "required": False,
        "default": None,
        "options": None,
        "multiple": False,
        "label": None,
        "help": None,
        "url": None,
        "placeholder": None,
    }
    config = controller_module.ProviderConfig.model_validate(expected)
    return config.model_dump(mode="json"), expected


def _api_provider_detail_response(controller_module: ModuleType) -> tuple[dict[str, object], dict[str, object]]:
    expected: dict[str, object] = {
        "schema_type": "openapi",
        "schema": "{}",
        "tools": [],
        "icon": {"background": "#252525", "content": "tool"},
        "description": "provider description",
        "credentials": {"auth_type": "none"},
        "privacy_policy": "",
        "custom_disclaimer": "",
        "labels": [],
    }
    detail = controller_module.ApiProviderDetailResponse.model_validate(expected)
    return detail.model_dump(mode="json", by_alias=True), expected


def _tool_label_response(
    controller_module: ModuleType, name: str = "search"
) -> tuple[dict[str, object], dict[str, object]]:
    expected: dict[str, object] = {"name": name, "label": _i18n(name), "icon": "search"}
    label = controller_module.ToolLabel.model_validate(expected)
    return label.model_dump(mode="json"), expected


# --- OAuth start + callback: visibility passthrough (PR #39840 review) ---
#
# The OAuth flow stashes the user-chosen visibility in the proxy context on the
# start endpoint, then reads it back on the callback to persist the credential.
# These tests pin down: (a) the value round-trips for the two supported levels,
# and (b) unknown/missing values collapse to ONLY_ME on both ends.


_OAUTH_PROVIDER_PATH = "langgenius/github/github"


def _invoke_oauth_start(
    controller_module: ModuleType,
    app: Flask,
    *,
    query_string: str = "",
    provider: str = _OAUTH_PROVIDER_PATH,
) -> Response:
    """Run OAuth start through the admitted manager and preserve the provider path."""
    api = controller_module.ToolPluginOAuthApi()
    path = f"/oauth/plugin/{provider}/tool/authorization-url"
    if query_string:
        path = f"{path}?{query_string}"
    with app.test_request_context(path, method="GET"):
        response = api.get(provider=provider)
        assert response.get_json() == {"authorization_url": "https://oauth.example.com/authorize"}
        cookie = response.headers["Set-Cookie"]
        assert "context_id=ctx-id" in cookie
        assert "HttpOnly" in cookie
        assert "SameSite=Lax" in cookie
        return response


@contextmanager
def _mock_oauth_start_deps(monkeypatch: pytest.MonkeyPatch) -> Generator[MagicMock]:
    """Mock everything ToolPluginOAuthApi.get calls out to and capture the
    create_proxy_context kwargs so tests can assert on extra_data."""
    monkeypatch.setattr(
        BuiltinToolManageService,
        "get_oauth_client",
        lambda *_args, **_kwargs: PluginOAuthClientConfig(
            "langgenius/github:1.0.0@aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", {"client_id": "abc"}
        ),
    )
    create_proxy_context = MagicMock(return_value="ctx-id")
    monkeypatch.setattr(OAuthProxyService, "create_proxy_context", create_proxy_context)
    auth_response = PluginOAuthAuthorizationUrlResponse(authorization_url="https://oauth.example.com/authorize")
    monkeypatch.setattr(OAuthHandler, "get_authorization_url", MagicMock(return_value=auth_response))
    yield create_proxy_context


def _invoke_oauth_callback(
    controller_module: ModuleType,
    app: Flask,
    *,
    stored_visibility: str | None,
    provider: str = _OAUTH_PROVIDER_PATH,
) -> Response:
    api = controller_module.ToolOAuthCallback()
    ctx = {"user_id": "user-oauth", "tenant_id": "tenant-oauth", "plugin_id": "langgenius/github", "provider": "github"}
    if stored_visibility is not None:
        ctx["visibility"] = stored_visibility
    with app.test_request_context(
        f"/oauth/plugin/{provider}/tool/callback",
        method="GET",
        headers={"Cookie": "context_id=ctx-id"},
    ):
        with patch.object(OAuthProxyService, "use_proxy_context", return_value=ctx):
            return api.get(provider=provider)


@contextmanager
def _mock_oauth_callback_deps(monkeypatch: pytest.MonkeyPatch, *, empty: bool = False) -> Generator[MagicMock]:
    """Mock everything ToolOAuthCallback.get calls out to and capture the
    add_builtin_tool_provider kwargs so tests can assert visibility."""
    monkeypatch.setattr(
        BuiltinToolManageService,
        "get_oauth_client",
        lambda *_args, **_kwargs: PluginOAuthClientConfig(
            "langgenius/github:1.0.0@aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", {"client_id": "abc"}
        ),
    )
    with (
        patch.object(
            BuiltinToolCredentials,
            "add_builtin_tool_provider",
            return_value={"result": "success", "id": "oauth-credential-1"},
        ) as add_provider,
        patch.object(
            OAuthHandler,
            "get_credentials_from_raw_request",
            return_value=PluginOAuthCredentialsResponse(
                credentials={} if empty else {"access_token": "tok"}, expires_at=-1
            ),
        ),
    ):
        yield add_provider


class TestToolProvidersCases:
    @staticmethod
    @pytest.fixture
    def controller_module() -> ModuleType:
        return tool_providers

    @staticmethod
    def test_tool_provider_list_calls_service_with_query(
        app: Flask, controller_module: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user = _mock_account()
        _set_current_account(monkeypatch, user, "tenant-456")

        service_payload, expected_response = _provider_list_item(controller_module, "builtin", "builtin")
        service_mock = MagicMock(return_value=[service_payload])
        monkeypatch.setattr(ToolCommonService, "list_tool_providers", service_mock)

        with app.test_request_context("/workspaces/current/tool-providers?type=builtin"):
            response = controller_module.ToolProviderListApi().get()

        assert response == [expected_response]
        service_mock.assert_called_once_with("tenant-456", "builtin")

    @staticmethod
    def test_builtin_provider_add_passes_payload(
        app: Flask, controller_module: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user = _mock_account()
        user.role = TenantAccountRole.ADMIN
        _set_current_account(monkeypatch, user, "tenant-456")

        payload = {
            "credentials": {"api_key": "sk-test"},
            "name": "MyTool",
            "type": controller_module.CredentialType.API_KEY,
        }

        with (
            app.test_request_context(
                "/workspaces/current/tool-provider/builtin/openai/add", method="POST", json=payload
            ),
            patch.object(
                BuiltinToolCredentials,
                "add_builtin_tool_provider",
                return_value={"result": "success", "id": "credential-1"},
            ) as service_mock,
        ):
            response = controller_module.ToolBuiltinProviderAddApi().post(provider="openai")

        assert response == {"result": "success", "id": "credential-1"}
        service_mock.assert_called_once_with(
            user_id=user.id,
            tenant_id="tenant-456",
            provider="openai",
            credentials={"api_key": "sk-test"},
            name="MyTool",
            api_type=controller_module.CredentialType.API_KEY,
            visibility=None,
        )

    @staticmethod
    def test_builtin_provider_tools_get(
        app: Flask, controller_module: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user = _mock_account("user-tenant-789")
        _set_current_account(monkeypatch, user, "tenant-789")

        service_payload, expected_response = _tool_response(controller_module, "tool-a")
        service_mock = MagicMock(return_value=[service_payload])
        monkeypatch.setattr(BuiltinToolManageService, "list_builtin_tool_provider_tools", service_mock)

        with app.test_request_context(
            "/workspaces/current/tool-provider/builtin/my-provider/tools",
            method="GET",
        ):
            response = controller_module.ToolBuiltinProviderListToolsApi().get(provider="my-provider")

        assert response == [expected_response]
        service_mock.assert_called_once_with("tenant-789", "my-provider")

    @staticmethod
    def test_builtin_provider_info_get(
        app: Flask, controller_module: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user = _mock_account("user-tenant-9")
        _set_current_account(monkeypatch, user, "tenant-9")
        service_payload, expected_response = _provider_entity_response(controller_module, "demo", "builtin")
        service_mock = MagicMock(return_value=service_payload)
        monkeypatch.setattr(BuiltinToolManageService, "get_builtin_tool_provider_info", service_mock)

        with app.test_request_context("/info", method="GET"):
            resp = controller_module.ToolBuiltinProviderInfoApi().get(provider="demo")

        assert resp == expected_response
        service_mock.assert_called_once_with("tenant-9", "demo")

    @staticmethod
    def test_builtin_provider_info_uses_core_to_dict_tool_projection(
        app: Flask, controller_module: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user = _mock_account("user-tenant-9")
        _set_current_account(monkeypatch, user, "tenant-9")
        tool_parameter = ToolParameter(
            name="system_files",
            label=I18nObject(en_US="System Files", zh_Hans="System Files"),
            type=ToolParameter.ToolParameterType.SYSTEM_FILES,
            form=ToolParameter.ToolParameterForm.LLM,
            input_schema=None,
        )
        tool = controller_module.ToolApiEntity(
            author="Dify",
            name="demo-tool",
            label=I18nObject(en_US="Demo Tool", zh_Hans="Demo Tool"),
            description=I18nObject(en_US="Demo Tool description", zh_Hans="Demo Tool description"),
            parameters=[tool_parameter],
            labels=[],
            output_schema={},
        )
        provider = CoreToolProviderApiEntity(
            id="demo-id",
            author="Dify",
            name="demo",
            description=I18nObject(en_US="demo description", zh_Hans="demo description"),
            icon="tool.svg",
            label=I18nObject(en_US="demo", zh_Hans="demo"),
            type=controller_module.ToolProviderType.BUILT_IN,
            masked_credentials={"api_key": "[__HIDDEN__]"},
            original_credentials={"api_key": "sk-secret"},
            tools=[tool],
        )
        service_mock = MagicMock(return_value=provider)
        monkeypatch.setattr(BuiltinToolManageService, "get_builtin_tool_provider_info", service_mock)

        with app.test_request_context("/info", method="GET"):
            resp = controller_module.ToolBuiltinProviderInfoApi().get(provider="demo")

        parameter = resp["tools"][0]["parameters"][0]
        assert parameter["type"] == "files"
        assert parameter["input_schema"] is None
        assert resp["team_credentials"] == {"api_key": "[__HIDDEN__]"}
        assert "masked_credentials" not in resp
        assert "original_credentials" not in resp

    @staticmethod
    def test_builtin_provider_credentials_get(
        app: Flask,
        controller_module: ModuleType,
        monkeypatch: pytest.MonkeyPatch,
        sqlite_session: Session,
    ) -> None:
        user = _mock_account("user-tenant-cred")
        tenant = _persist_workspace(sqlite_session, user, "tenant-cred")
        credential = _provider_credential(
            tenant_id=tenant.id,
            user_id=user.id,
            credential_name="Credential",
        )
        other_tenant = Tenant(name="other-tenant")
        other_tenant.id = _stable_uuid("tenant:other-tenant")
        other_credential = _provider_credential(
            tenant_id=other_tenant.id,
            user_id=user.id,
            credential_name="Other Tenant Credential",
        )
        sqlite_session.add_all([credential, other_tenant, other_credential])
        sqlite_session.commit()
        _set_current_account(monkeypatch, user, tenant.id)

        with (
            _mock_credential_encryption(),
            app.test_request_context("/creds", method="GET"),
        ):
            response = controller_module.ToolBuiltinProviderGetCredentialsApi().get(provider="demo")

        assert [item["id"] for item in response] == [credential.id]
        assert response[0]["name"] == "Credential"
        assert response[0]["credentials"] == {"api_key": "[__HIDDEN__]"}
        assert response[0]["created_by"] == user.id
        assert other_credential.id not in {item["id"] for item in response}

    @staticmethod
    def test_builtin_provider_credentials_get_reads_repeated_include_ids(
        app: Flask,
        controller_module: ModuleType,
        monkeypatch: pytest.MonkeyPatch,
        sqlite_session: Session,
    ) -> None:
        user = _mock_account("user-tenant-cred")
        tenant = _persist_workspace(sqlite_session, user, "tenant-cred")
        visible_credential = _provider_credential(
            tenant_id=tenant.id,
            user_id=user.id,
            credential_name="Visible Credential",
        )
        other_user = _mock_account("other-user")
        borrowed_credential = _provider_credential(
            tenant_id=tenant.id,
            user_id=other_user.id,
            credential_name="Borrowed Credential",
            visibility=PermissionEnum.ONLY_ME,
        )
        other_membership = TenantAccountJoin(
            tenant_id=tenant.id,
            account_id=other_user.id,
            role=TenantAccountRole.NORMAL,
        )
        sqlite_session.add_all([visible_credential, other_user, other_membership, borrowed_credential])
        sqlite_session.commit()

        _set_current_account(monkeypatch, user, tenant.id)
        request_path = (
            f"/creds?include_credential_ids={visible_credential.id}&include_credential_ids={borrowed_credential.id}"
        )
        with (
            _mock_credential_encryption(),
            app.test_request_context(request_path, method="GET"),
        ):
            api = controller_module.ToolBuiltinProviderGetCredentialsApi()
            response = api.get(provider="demo")

        assert [item["id"] for item in response] == [visible_credential.id, borrowed_credential.id]
        assert response[0]["from_other_member"] is False
        assert response[1]["from_other_member"] is True

    @staticmethod
    def test_api_provider_remote_schema_get(
        app: Flask, controller_module: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user = _mock_account()
        _set_current_account(monkeypatch, user, "tenant-10")
        openapi_schema = '{"openapi":"3.0.0","info":{"title":"Demo API","version":"1.0.0"},"paths":{}}'
        service_mock = MagicMock(return_value={"schema": openapi_schema})
        monkeypatch.setattr(controller_module.ApiToolManageService, "get_api_tool_provider_remote_schema", service_mock)

        with app.test_request_context("/remote?url=https://example.com/"):
            resp = controller_module.ToolApiProviderGetRemoteSchemaApi().get()

        assert resp == {"schema": openapi_schema}
        service_mock.assert_called_once_with(user.id, "tenant-10", "https://example.com/")

    @staticmethod
    def test_api_provider_list_tools_get(
        app: Flask, controller_module: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user = _mock_account()
        _set_current_account(monkeypatch, user, "tenant-11")
        service_payload, expected_response = _tool_response(controller_module, "t")
        service_mock = MagicMock(return_value=[service_payload])
        monkeypatch.setattr(controller_module.ApiToolManageService, "list_api_tool_provider_tools", service_mock)

        with app.test_request_context("/tools?provider=foo"):
            resp = controller_module.ToolApiProviderListToolsApi().get()

        assert resp == [expected_response]
        service_mock.assert_called_once_with(user.id, "tenant-11", "foo")

    @staticmethod
    def test_api_provider_get(app: Flask, controller_module: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
        user = _mock_account()
        _set_current_account(monkeypatch, user, "tenant-12")
        service_payload, expected_response = _api_provider_detail_response(controller_module)
        providers = {("tenant-12", "foo"): service_payload}

        def get_api_tool_provider(
            _self: ApiToolManageService, user_id: str, tenant_id: str, provider: str
        ) -> dict[str, object]:
            """Serve the providers above; unknown ones raise like the real service."""
            if (tenant_id, provider) not in providers:
                raise ValueError(f"you have not added provider {provider}")
            return providers[(tenant_id, provider)]

        monkeypatch.setattr(controller_module.ApiToolManageService, "get_api_tool_provider", get_api_tool_provider)

        with app.test_request_context("/get?provider=foo"):
            resp = controller_module.ToolApiProviderGetApi().get()

        assert resp == expected_response

    @staticmethod
    def test_builtin_provider_credentials_schema_get(
        app: Flask, controller_module: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user = _mock_account("user-tenant-13")
        _set_current_account(monkeypatch, user, "tenant-13")
        service_payload, expected_response = _provider_config_response(controller_module)
        service_mock = MagicMock(return_value=[service_payload])
        monkeypatch.setattr(
            BuiltinToolManageService,
            "list_builtin_provider_credentials_schema",
            service_mock,
        )

        with app.test_request_context("/schema", method="GET"):
            resp = controller_module.ToolBuiltinProviderCredentialsSchemaApi().get(
                provider="demo", credential_type="api-key"
            )

        assert resp == [expected_response]
        service_mock.assert_called_once()

    @staticmethod
    def test_builtin_tools_list(app: Flask, controller_module: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
        user = _mock_account()
        _set_current_account(monkeypatch, user, "tenant-bt")

        provider, expected_response = _provider_entity_response(controller_module, "builtin", "builtin")
        monkeypatch.setattr(
            BuiltinToolManageService,
            "list_builtin_tools",
            MagicMock(return_value=[provider]),
        )

        with app.test_request_context("/tools/builtin"):
            resp = controller_module.ToolBuiltinListApi().get()

        assert resp == [expected_response]

    @staticmethod
    def test_api_tools_list(app: Flask, controller_module: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
        user = _mock_account("user-tenant-api")
        _set_current_account(monkeypatch, user, "tenant-api")

        provider, expected_response = _provider_entity_response(controller_module, "api", "api")
        monkeypatch.setattr(
            controller_module.ApiToolManageService,
            "list_api_tools",
            MagicMock(return_value=[provider]),
        )

        with app.test_request_context("/tools/api"):
            resp = controller_module.ToolApiListApi().get()

        assert resp == [expected_response]

    @staticmethod
    def test_tool_labels_list(app: Flask, controller_module: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
        user = _mock_account("user-label")
        _set_current_account(monkeypatch, user, "tenant-labels")
        service_payload, expected_response = _tool_label_response(controller_module, "a")
        monkeypatch.setattr(controller_module.ToolLabelsService, "list_tool_labels", lambda: [service_payload])

        with app.test_request_context("/tool-labels"):
            resp = controller_module.ToolLabelsApi().get()

        assert resp == [expected_response]

    @staticmethod
    @pytest.mark.parametrize(
        ("query_visibility", "expected_stored"),
        [
            ("only_me", "only_me"),
            ("all_team_members", "all_team_members"),
        ],
    )
    def test_tool_plugin_oauth_url_stashes_valid_visibility(
        app: Flask,
        controller_module: ModuleType,
        monkeypatch: pytest.MonkeyPatch,
        query_visibility: str,
        expected_stored: str,
    ) -> None:
        user = _mock_account("user-oauth")
        user.role = TenantAccountRole.ADMIN
        _set_current_account(monkeypatch, user, "tenant-oauth")

        with _mock_oauth_start_deps(monkeypatch) as create_proxy_context:
            _invoke_oauth_start(
                controller_module,
                app,
                query_string=f"visibility={query_visibility}",
            )

        _, kwargs = create_proxy_context.call_args
        assert kwargs["extra_data"] == {
            "visibility": expected_stored,
            "plugin_unique_identifier": "langgenius/github:1.0.0@aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        }

    @staticmethod
    @pytest.mark.parametrize("query_string", ["", "visibility=partial_members", "visibility=nonsense"])
    def test_tool_plugin_oauth_url_unknown_visibility_falls_back_to_only_me(
        app: Flask,
        controller_module: ModuleType,
        monkeypatch: pytest.MonkeyPatch,
        query_string: str,
    ) -> None:
        """Missing, partial_members (rejected for plugin creds), and garbage inputs
        all collapse to only_me — OAuth tokens are personal by default."""
        user = _mock_account("user-oauth-fallback")
        user.role = TenantAccountRole.ADMIN
        _set_current_account(monkeypatch, user, "tenant-oauth")

        with _mock_oauth_start_deps(monkeypatch) as create_proxy_context:
            _invoke_oauth_start(
                controller_module,
                app,
                query_string=query_string,
            )

        _, kwargs = create_proxy_context.call_args
        assert kwargs["extra_data"] == {
            "visibility": "only_me",
            "plugin_unique_identifier": "langgenius/github:1.0.0@aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        }

    @staticmethod
    def test_tool_oauth_callback_denies_empty_grant(
        app: Flask, controller_module: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An empty grant must not create a connection or return a successful redirect."""
        with _mock_oauth_callback_deps(monkeypatch, empty=True) as add_provider:
            with pytest.raises(Forbidden, match="no OAuth credentials"):
                _invoke_oauth_callback(controller_module, app, stored_visibility="only_me")
            add_provider.assert_not_called()

    @staticmethod
    def test_tool_oauth_callback_rejects_replaced_package_before_dispatch(
        app: Flask, controller_module: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        context = {
            "user_id": "user-oauth",
            "tenant_id": "tenant-oauth",
            "plugin_id": "langgenius/github",
            "provider": "github",
            "plugin_unique_identifier": f"langgenius/github:1.0.0@{'a' * 64}",
        }
        config = PluginOAuthClientConfig(f"langgenius/github:2.0.0@{'b' * 64}", {"client_secret": "test-secret"})
        monkeypatch.setattr(OAuthProxyService, "use_proxy_context", lambda _context_id: context)
        monkeypatch.setattr(BuiltinToolManageService, "get_oauth_client", lambda *_args, **_kwargs: config)

        def unexpected_dispatch(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("Changed packages must not receive OAuth credentials")

        monkeypatch.setattr(OAuthHandler, "get_credentials_from_raw_request", unexpected_dispatch)
        api = controller_module.ToolOAuthCallback()
        with app.test_request_context("/", headers={"Cookie": "context_id=ctx-id"}):
            with pytest.raises(Forbidden, match="Plugin changed"):
                api.get(provider=_OAUTH_PROVIDER_PATH)

    @staticmethod
    @pytest.mark.parametrize(
        ("stored", "expected"),
        [
            ("only_me", "only_me"),
            ("all_team_members", "all_team_members"),
        ],
    )
    def test_tool_oauth_callback_persists_stored_visibility(
        app: Flask,
        controller_module: ModuleType,
        monkeypatch: pytest.MonkeyPatch,
        stored: str,
        expected: str,
    ) -> None:
        with _mock_oauth_callback_deps(monkeypatch) as add_provider:
            response = _invoke_oauth_callback(controller_module, app, stored_visibility=stored)

        assert response.status_code == 302
        assert response.location == (
            f"{controller_module.dify_config.CONSOLE_WEB_URL}/oauth-callback?connection_id=oauth-credential-1"
        )

        _, kwargs = add_provider.call_args
        assert kwargs["visibility"] == expected
        assert kwargs["api_type"] == controller_module.CredentialType.OAUTH2

    @staticmethod
    @pytest.mark.parametrize("stored", [None, "partial_members", "garbage"])
    def test_tool_oauth_callback_unknown_stored_visibility_falls_back_to_only_me(
        app: Flask,
        controller_module: ModuleType,
        monkeypatch: pytest.MonkeyPatch,
        stored: str | None,
    ) -> None:
        """Older proxy contexts (pre-feature) and anything unexpected must default
        to only_me — matches the safe-default we apply on the start endpoint."""
        with _mock_oauth_callback_deps(monkeypatch) as add_provider:
            _invoke_oauth_callback(controller_module, app, stored_visibility=stored)

        _, kwargs = add_provider.call_args
        assert kwargs["visibility"] == "only_me"


# spec: workspace-rbac/legacy-workspace-roles-govern-access-when-rbac-is-disabled
@pytest.mark.parametrize(
    ("handler", "permission"),
    [
        (ToolBuiltinProviderAddApi().post, RBACPermission.CREDENTIAL_CREATE),
        (ToolBuiltinProviderDeleteApi().post, RBACPermission.CREDENTIAL_MANAGE),
        (ToolBuiltinProviderUpdateApi().post, RBACPermission.CREDENTIAL_MANAGE),
        (ToolBuiltinProviderSetDefaultApi().post, RBACPermission.CREDENTIAL_USE),
        (ToolPluginOAuthApi().get, RBACPermission.CREDENTIAL_MANAGE),
        (ToolOAuthCustomClient().post, RBACPermission.CREDENTIAL_MANAGE),
        (ToolOAuthCustomClient().get, RBACPermission.CREDENTIAL_MANAGE),
        (ToolOAuthCustomClient().delete, RBACPermission.CREDENTIAL_MANAGE),
        (ToolApiProviderAddApi().post, RBACPermission.TOOL_MANAGE),
        (ToolApiProviderUpdateApi().post, RBACPermission.TOOL_MANAGE),
        (ToolApiProviderDeleteApi().post, RBACPermission.TOOL_MANAGE),
        (workflow_tools.ToolWorkflowProviderCreateApi().post, RBACPermission.TOOL_MANAGE),
        (workflow_tools.ToolWorkflowProviderUpdateApi().post, RBACPermission.TOOL_MANAGE),
        (workflow_tools.ToolWorkflowProviderDeleteApi().post, RBACPermission.TOOL_MANAGE),
    ],
    ids=lambda value: getattr(value, "__qualname__", str(value)),
)
def test_management_permission_precedes_initialization_and_payload(
    app: Flask,
    monkeypatch: pytest.MonkeyPatch,
    config_overrides: Callable[..., None],
    rbac_domain: RBACDomain,
    handler: Callable[..., object],
    permission: RBACPermission,
) -> None:
    """Reject non-managers first. Under RBAC use the declared workspace scene even for a normal member."""
    user = _mock_account()
    user.status = AccountStatus.UNINITIALIZED
    _set_current_account(monkeypatch, user, "tenant")
    [check] = rbac_checks(handler)
    assert check.scene == permission
    assert isinstance(check.locator, Workspace)
    with app.test_request_context("/", method=handler.__name__.upper(), json={}):
        with pytest.raises(Forbidden):
            handler()
        user.role = TenantAccountRole.ADMIN
        with pytest.raises(AccountNotInitializedError):
            handler()
        assert rbac_domain.transport.requests == []
        config_overrides(RBAC_ENABLED=True)
        rbac_domain.transport.response = {"allowed": False}
        with pytest.raises(Forbidden):
            handler()
        assert rbac_domain.transport.only_request.json == {
            "tenant_id": "tenant",
            "account_id": user.id,
            "scene": permission.value,
        }
        user.role = TenantAccountRole.NORMAL
        rbac_domain.transport.response = {"allowed": True}
        with pytest.raises(AccountNotInitializedError):
            handler()


def test_tool_labels_check_initialization_before_license(app: Flask, monkeypatch: pytest.MonkeyPatch) -> None:
    """An uninitialized account fails before the deployment's force-logout response."""
    user = _mock_account()
    _set_current_account(monkeypatch, user, "tenant")
    monkeypatch.setattr(SystemFeatureService, "allows_console_license_access", staticmethod(lambda: False))
    user.status = AccountStatus.UNINITIALIZED
    with app.test_request_context("/tool-labels"):
        with pytest.raises(AccountNotInitializedError):
            ToolLabelsApi().get()
        user.status = AccountStatus.ACTIVE
        with pytest.raises(UnauthorizedAndForceLogout):
            ToolLabelsApi().get()


def test_missing_csrf_precedes_tool_permissions(
    app: Flask, monkeypatch: pytest.MonkeyPatch, config_overrides: Callable[..., None], rbac_domain: RBACDomain
) -> None:
    """A browser request missing its CSRF proof cannot reach workspace authorization or payload validation."""
    config_overrides(LOGIN_DISABLED=False, RBAC_ENABLED=True)
    _set_current_account(monkeypatch, _mock_account(), "tenant")
    with app.test_request_context("/console/api/workspaces/current/tool-provider/api/add", method="POST", json={}):
        with pytest.raises(Unauthorized, match="CSRF token"):
            ToolApiProviderAddApi().post()
    assert rbac_domain.transport.requests == []
