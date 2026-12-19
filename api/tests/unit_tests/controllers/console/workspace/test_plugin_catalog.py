from datetime import datetime
from inspect import unwrap
from typing import NamedTuple
from unittest.mock import patch

import pytest
from flask import Flask

from controllers.console.workspace.plugin_catalog import (
    ParserAsset,
    ParserIcon,
    ParserLatest,
    ParserList,
    ParserPluginIdentifierQuery,
    ParserReadme,
    PluginAssetApi,
    PluginCategoryListApi,
    PluginFetchManifestApi,
    PluginFetchMarketplacePkgApi,
    PluginIconApi,
    PluginInstalledIdsApi,
    PluginInstalledIdsQuery,
    PluginListApi,
    PluginListInstallationsFromIdsApi,
    PluginListLatestVersionsApi,
    PluginReadmeApi,
)
from core.plugin.entities.plugin import PluginCategory, PluginDeclaration, PluginEntity, PluginInstallation
from core.tools.entities.api_entities import ToolProviderApiEntity
from core.tools.entities.common_entities import I18nObject
from core.tools.entities.tool_entities import ToolProviderEntity, ToolProviderIdentity
from domain.plugins.catalog import CategoryFilter
from enums.tool import ToolProviderType
from extensions.ext_application_services import ApplicationServices
from machinery.context import RequestContext
from services.plugin.catalog_contracts import CatalogPage, CatalogRequestError, CategoryPage, LatestPluginCache
from services.plugin.catalog_gateway import builtin_tools
from tests.helpers.unit.controllers.error_body import raised_error

CONTEXT = RequestContext("request", None, "u1", "t1")


@pytest.fixture(autouse=True)
def catalog_app(app: Flask, application_service_graph: ApplicationServices, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(app.extensions, "application_services", application_service_graph)


def _plugin_category_list_item(category: str = "tool") -> dict[str, object]:
    now = datetime(2023, 1, 1, 0, 0, 0)
    return {
        "id": "entity-1",
        "created_at": now,
        "updated_at": now,
        "tenant_id": "t1",
        "endpoints_setups": 0,
        "endpoints_active": 0,
        "runtime_type": "remote",
        "source": "marketplace",
        "meta": {},
        "plugin_id": "test-author/test-plugin",
        "plugin_unique_identifier": "test-author/test-plugin:1.0.0@checksum",
        "version": "1.0.0",
        "checksum": "checksum",
        "name": "test-plugin",
        "installation_id": "entity-1",
        "declaration": {
            "version": "1.0.0",
            "author": "test-author",
            "name": "test-plugin",
            "description": {"en_US": "Test plugin"},
            "icon": "icon.svg",
            "label": {"en_US": "Test Plugin"},
            "category": category,
            "created_at": now,
            "resource": {"memory": 268435456, "permission": None},
            "plugins": {"tools": ["provider/test.yaml"]},
            "meta": {"version": "1.0.0"},
            "tool": {
                "identity": {
                    "author": "test-author",
                    "name": "test-plugin",
                    "description": {"en_US": "Test plugin"},
                    "icon": "icon.svg",
                    "label": {"en_US": "Test Plugin"},
                }
            },
        },
    }


def _builtin_tool_provider_item() -> dict[str, object]:
    return {
        "id": "builtin",
        "author": "dify",
        "name": "builtin",
        "plugin_id": "",
        "plugin_unique_identifier": "",
        "description": {"en_US": "Builtin tool provider"},
        "icon": "icon.svg",
        "icon_dark": "",
        "label": {"en_US": "Builtin"},
        "type": "builtin",
        "team_credentials": {},
        "is_team_authorization": False,
        "allow_delete": True,
        "tools": [],
        "labels": [],
    }


def _plugin_declaration_payload() -> dict[str, object]:
    return {
        "version": "1.2.3",
        "author": "langgenius",
        "name": "demo_plugin",
        "description": {"en_US": "Demo plugin"},
        "icon": "icon.svg",
        "icon_dark": None,
        "label": {"en_US": "Demo Plugin"},
        "created_at": "2024-01-02T03:04:05",
        "resource": {"memory": 268435456, "permission": None},
        "plugins": {"tools": ["provider/demo.yaml"]},
        "tags": ["search", "demo"],
        "repo": "https://github.com/langgenius/demo",
        "verified": True,
        "meta": {"minimum_dify_version": "0.15.0", "version": "1.2.3"},
    }


def _expected_i18n(en_us: str) -> dict[str, str]:
    return {"en_US": en_us, "zh_Hans": en_us, "pt_BR": en_us, "ja_JP": en_us}


def _expected_plugin_declaration_dump() -> dict[str, object]:
    return {
        "version": "1.2.3",
        "author": "langgenius",
        "name": "demo_plugin",
        "description": _expected_i18n("Demo plugin"),
        "icon": "icon.svg",
        "icon_dark": None,
        "label": _expected_i18n("Demo Plugin"),
        "category": "extension",
        "created_at": "2024-01-02T03:04:05",
        "resource": {"memory": 268435456, "permission": None},
        "plugins": {
            "tools": ["provider/demo.yaml"],
            "models": [],
            "endpoints": [],
            "datasources": [],
            "triggers": [],
        },
        "tags": ["search", "demo"],
        "repo": "https://github.com/langgenius/demo",
        "verified": True,
        "tool": None,
        "model": None,
        "endpoint": None,
        "agent_strategy": None,
        "datasource": None,
        "trigger": None,
        "meta": {"minimum_dify_version": "0.15.0", "version": "1.2.3"},
    }


def _plugin_installation_payload() -> dict[str, object]:
    return {
        "id": "installation-row-1",
        "created_at": "2024-01-02T03:04:05",
        "updated_at": "2024-01-03T04:05:06",
        "tenant_id": "tenant-1",
        "endpoints_setups": 2,
        "endpoints_active": 1,
        "runtime_type": "remote",
        "source": "marketplace",
        "meta": {"from": "marketplace"},
        "plugin_id": "langgenius/demo_plugin",
        "plugin_unique_identifier": "langgenius/demo_plugin:1.2.3@sha256:abc",
        "version": "1.2.3",
        "checksum": "sha256:abc",
        "declaration": _plugin_declaration_payload(),
    }


def _plugin_entity_payload() -> dict[str, object]:
    return {
        **_plugin_installation_payload(),
        "name": "demo_plugin",
        "installation_id": "installation-row-1",
    }


def _plugin_declaration() -> PluginDeclaration:
    return PluginDeclaration.model_validate(_plugin_declaration_payload())


def _plugin_installation() -> PluginInstallation:
    return PluginInstallation.model_validate(_plugin_installation_payload())


def _plugin_entity() -> PluginEntity:
    return PluginEntity.model_validate(_plugin_entity_payload())


def _expected_plugin_installation_dump() -> dict[str, object]:
    return {
        "id": "installation-row-1",
        "created_at": "2024-01-02T03:04:05",
        "updated_at": "2024-01-03T04:05:06",
        "tenant_id": "tenant-1",
        "endpoints_setups": 2,
        "endpoints_active": 1,
        "runtime_type": "remote",
        "source": "marketplace",
        "meta": {"from": "marketplace"},
        "plugin_id": "langgenius/demo_plugin",
        "plugin_unique_identifier": "langgenius/demo_plugin:1.2.3@sha256:abc",
        "version": "1.2.3",
        "checksum": "sha256:abc",
        "declaration": _expected_plugin_declaration_dump(),
    }


def _expected_plugin_entity_dump() -> dict[str, object]:
    return {
        **_expected_plugin_installation_dump(),
        "name": "demo_plugin",
        "installation_id": "installation-row-1",
    }


def _latest_plugin_cache() -> LatestPluginCache:
    return LatestPluginCache(
        plugin_id="langgenius/demo_plugin",
        version="1.3.0",
        unique_identifier="langgenius/demo_plugin:1.3.0@sha256:def",
        status="active",
        deprecated_reason="",
        alternative_plugin_id="",
    )


def _expected_latest_plugin_cache_dump() -> dict[str, str]:
    return {
        "plugin_id": "langgenius/demo_plugin",
        "version": "1.3.0",
        "unique_identifier": "langgenius/demo_plugin:1.3.0@sha256:def",
        "status": "active",
        "deprecated_reason": "",
        "alternative_plugin_id": "",
    }


class TestPluginListLatestVersionsApi:
    def test_success(self, app: Flask) -> None:
        api = PluginListLatestVersionsApi()
        method = unwrap(api.post)

        payload = {"plugin_ids": ["langgenius/demo_plugin", "langgenius/missing_plugin"]}
        versions = {
            "langgenius/demo_plugin": _latest_plugin_cache(),
            "langgenius/missing_plugin": None,
        }

        with (
            app.test_request_context("/", json=payload),
            patch("services.plugin.catalog_service.PluginCatalogService.list_latest_versions", return_value=versions),
        ):
            result = method(api, ParserLatest.model_validate(payload), CONTEXT)

        assert result == {
            "versions": {
                "langgenius/demo_plugin": _expected_latest_plugin_cache_dump(),
                "langgenius/missing_plugin": None,
            }
        }

    def test_daemon_error(self, app: Flask) -> None:
        api = PluginListLatestVersionsApi()
        method = unwrap(api.post)

        payload = {"plugin_ids": ["p1"]}

        with (
            app.test_request_context("/", json=payload),
            patch(
                "services.plugin.catalog_service.PluginCatalogService.list_latest_versions",
                side_effect=CatalogRequestError("error"),
            ),
        ):
            result = raised_error(lambda: method(api, ParserLatest.model_validate(payload), CONTEXT))
            assert result == ({"code": "plugin_error", "message": "error"}, 400)


class TestPluginListApi:
    def test_plugin_list(self, app: Flask) -> None:
        api = PluginListApi()
        method = unwrap(api.get)

        plugins_with_total = CatalogPage(plugins=[_plugin_entity().model_dump()], total=1)

        with (
            app.test_request_context("/?page=1&page_size=10"),
            patch(
                "services.plugin.catalog_service.PluginCatalogService.list_with_total",
                return_value=plugins_with_total,
            ) as mock_list_with_total,
        ):
            result = method(api, ParserList(page=1, page_size=10), CONTEXT)

        assert result == {"plugins": [_expected_plugin_entity_dump()], "total": 1}
        mock_list_with_total.assert_called_once_with(CONTEXT, 1, 10)


class TestPluginCategoryListApi:
    def test_plugin_category_list(self, app: Flask) -> None:
        api = PluginCategoryListApi()
        method = unwrap(api.get)
        plugin_item = _plugin_category_list_item()
        builtin_item = _builtin_tool_provider_item()
        mock_list = CategoryPage(plugins=[plugin_item], has_more=True, builtin_tools=[builtin_item])

        with (
            app.test_request_context("/?page=2&page_size=10&query=weather&tags=search&tags=rag&language=zh_Hans"),
            patch(
                "services.plugin.catalog_service.PluginCatalogService.list_by_category", return_value=mock_list
            ) as list_mock,
        ):
            result = method(api, CONTEXT, "tool")

        list_mock.assert_called_once_with(
            CONTEXT,
            "tool",
            2,
            10,
            query="weather",
            tags=["search", "rag"],
            language="zh_Hans",
        )
        assert result["plugins"][0]["id"] == "entity-1"
        assert result["plugins"][0]["plugin_unique_identifier"] == "test-author/test-plugin:1.0.0@checksum"
        assert result["builtin_tools"][0]["id"] == "builtin"
        assert result["builtin_tools"][0]["type"] == "builtin"
        assert result["has_more"] is True
        assert "total" not in result

    def test_builtin_tool_providers_use_the_category_list_filters(self) -> None:
        search_provider = ToolProviderApiEntity(
            id="search-provider",
            author="dify",
            name="search-provider",
            description=I18nObject(en_US="Search provider", zh_Hans="搜索工具"),
            icon="icon.svg",
            label=I18nObject(en_US="Search", zh_Hans="搜索"),
            type=ToolProviderType.BUILT_IN,
            labels=["search"],
        )
        rag_provider = ToolProviderApiEntity(
            id="rag-provider",
            author="dify",
            name="rag-provider",
            description=I18nObject(en_US="RAG provider", zh_Hans="知识库工具"),
            icon="icon.svg",
            label=I18nObject(en_US="RAG", zh_Hans="知识库"),
            type=ToolProviderType.BUILT_IN,
            labels=["rag"],
        )

        class Provider(NamedTuple):
            entity: ToolProviderEntity

        with (
            patch("services.plugin.catalog_gateway.ToolManager.list_default_builtin_providers", return_value=[]),
            patch(
                "services.plugin.catalog_gateway.ToolManager.list_hardcoded_providers",
                return_value=[
                    Provider(
                        ToolProviderEntity.model_construct(
                            identity=ToolProviderIdentity.model_validate(item.model_dump())
                        )
                    )
                    for item in (search_provider, rag_provider)
                ],
            ),
            patch("services.plugin.catalog_gateway.is_filtered", return_value=False),
            patch(
                "services.plugin.catalog_gateway.ToolTransformService.builtin_provider_to_user_provider",
                side_effect=[search_provider, rag_provider],
            ),
            patch("services.plugin.catalog_gateway.ToolTransformService.repack_provider"),
            patch(
                "services.plugin.catalog_gateway.BuiltinToolProviderSort.sort",
                side_effect=lambda providers: providers,
            ),
        ):
            result = builtin_tools("t1", CategoryFilter("搜索", ["search", "weather"], "zh_Hans"))

        assert [provider["id"] for provider in result] == ["search-provider"]

    def test_non_tool_category_does_not_include_builtin_tools(self, app: Flask) -> None:
        api = PluginCategoryListApi()
        method = unwrap(api.get)
        mock_list = CategoryPage(
            plugins=[_plugin_category_list_item(category="datasource")], has_more=False, builtin_tools=[]
        )

        with (
            app.test_request_context("/?page=1&page_size=10"),
            patch("services.plugin.catalog_service.PluginCatalogService.list_by_category", return_value=mock_list),
        ):
            result = method(api, CONTEXT, "datasource")

        assert result["plugins"][0]["id"] == "entity-1"
        assert result["builtin_tools"] == []
        assert result["has_more"] is False

    def test_invalid_category(self, app: Flask) -> None:
        api = PluginCategoryListApi()
        method = unwrap(api.get)

        with (
            app.test_request_context("/?page=1&page_size=10"),
        ):
            result = raised_error(lambda: method(api, CONTEXT, "unknown"))

        assert result == ({"code": "invalid_param", "message": "invalid plugin category"}, 400)

    def test_daemon_error(self, app: Flask) -> None:
        api = PluginCategoryListApi()
        method = unwrap(api.get)

        with (
            app.test_request_context("/?page=1&page_size=10"),
            patch(
                "services.plugin.catalog_service.PluginCatalogService.list_by_category",
                side_effect=CatalogRequestError("error"),
            ),
        ):
            result = raised_error(lambda: method(api, CONTEXT, "tool"))

        assert result == ({"code": "plugin_error", "message": "error"}, 400)


class TestPluginIconApi:
    def test_plugin_icon(self, app: Flask) -> None:
        api = PluginIconApi()
        method = unwrap(api.get)

        with (
            app.test_request_context("/?tenant_id=t1&filename=a.png"),
            patch("services.plugin.catalog_gateway.DaemonCatalog.get_asset", return_value=(b"x", "image/png")),
        ):
            response = method(api, ParserIcon.model_validate({"tenant_id": "t1", "filename": "a.png"}))

        assert response.mimetype == "image/png"


class TestPluginAssetApi:
    def test_plugin_asset(self, app: Flask) -> None:
        api = PluginAssetApi()
        method = unwrap(api.get)

        with (
            app.test_request_context("/?plugin_unique_identifier=p&file_name=a.bin"),
            patch("services.plugin.catalog_gateway.DaemonCatalog.extract_asset", return_value=b"x"),
        ):
            response = method(
                api, ParserAsset.model_validate({"plugin_unique_identifier": "p", "file_name": "a.bin"}), CONTEXT
            )

        assert response.mimetype == "application/octet-stream"


class TestPluginReadmeApi:
    def test_fetch_readme(self, app: Flask) -> None:
        api = PluginReadmeApi()
        method = unwrap(api.get)

        with (
            app.test_request_context("/?plugin_unique_identifier=p"),
            patch("services.plugin.catalog_gateway.DaemonCatalog.fetch_plugin_readme", return_value="readme"),
        ):
            result = method(api, ParserReadme.model_validate({"plugin_unique_identifier": "p"}), CONTEXT)

        assert result["readme"] == "readme"


class TestPluginListInstallationsFromIdsApi:
    def test_success(self, app: Flask) -> None:
        api = PluginListInstallationsFromIdsApi()
        method = unwrap(api.post)

        payload = {"plugin_ids": ["langgenius/demo_plugin"]}

        with (
            app.test_request_context("/", json=payload),
            patch(
                "services.plugin.catalog_service.PluginCatalogService.list_installations_from_ids",
                return_value=[_plugin_installation().model_dump()],
            ),
        ):
            result = method(api, ParserLatest.model_validate(payload), CONTEXT)

        assert result == {"plugins": [_expected_plugin_installation_dump()]}

    def test_daemon_error(self, app: Flask) -> None:
        api = PluginListInstallationsFromIdsApi()
        method = unwrap(api.post)

        payload = {"plugin_ids": ["p1"]}

        with (
            app.test_request_context("/", json=payload),
            patch(
                "services.plugin.catalog_service.PluginCatalogService.list_installations_from_ids",
                side_effect=CatalogRequestError("error"),
            ),
        ):
            result = raised_error(lambda: method(api, ParserLatest.model_validate(payload), CONTEXT))
            assert result == ({"code": "plugin_error", "message": "error"}, 400)


class TestPluginInstalledIdsApi:
    def test_success(self, app: Flask) -> None:
        api = PluginInstalledIdsApi()
        method = unwrap(api.get)

        with (
            app.test_request_context("/?category=tool"),
            patch(
                "services.plugin.catalog_service.PluginCatalogService.list_installed_plugin_ids",
                return_value=["langgenius/openai", "langgenius/anthropic"],
            ) as list_installed_plugin_ids,
        ):
            result = method(api, PluginInstalledIdsQuery.model_validate({"category": "tool"}), CONTEXT)

        assert result == {"plugin_ids": ["langgenius/openai", "langgenius/anthropic"]}
        list_installed_plugin_ids.assert_called_once_with(CONTEXT, PluginCategory.Tool)

    def test_daemon_error(self, app: Flask) -> None:
        api = PluginInstalledIdsApi()
        method = unwrap(api.get)

        with (
            app.test_request_context("/?category=tool"),
            patch(
                "services.plugin.catalog_service.PluginCatalogService.list_installed_plugin_ids",
                side_effect=CatalogRequestError("error"),
            ),
        ):
            result = raised_error(
                lambda: method(api, PluginInstalledIdsQuery.model_validate({"category": "tool"}), CONTEXT)
            )

        assert result == ({"code": "plugin_error", "message": "error"}, 400)


class TestPluginFetchMarketplacePkgApi:
    def test_success(self, app: Flask) -> None:
        api = PluginFetchMarketplacePkgApi()
        method = unwrap(api.get)

        with (
            app.test_request_context("/?plugin_unique_identifier=p"),
            patch(
                "services.plugin.catalog_service.PluginCatalogService.fetch_marketplace_pkg",
                return_value=_plugin_declaration().model_dump(),
            ),
        ):
            result = method(api, ParserPluginIdentifierQuery.model_validate({"plugin_unique_identifier": "p"}), CONTEXT)

        assert result == {"manifest": _expected_plugin_declaration_dump()}

    def test_daemon_error(self, app: Flask) -> None:
        api = PluginFetchMarketplacePkgApi()
        method = unwrap(api.get)

        with (
            app.test_request_context("/?plugin_unique_identifier=p"),
            patch(
                "services.plugin.catalog_service.PluginCatalogService.fetch_marketplace_pkg",
                side_effect=CatalogRequestError("error"),
            ),
        ):
            result = raised_error(
                lambda: method(
                    api, ParserPluginIdentifierQuery.model_validate({"plugin_unique_identifier": "p"}), CONTEXT
                )
            )
            assert result == ({"code": "plugin_error", "message": "error"}, 400)


class TestPluginFetchManifestApi:
    def test_success(self, app: Flask) -> None:
        api = PluginFetchManifestApi()
        method = unwrap(api.get)

        manifest = _plugin_declaration().model_dump()

        with (
            app.test_request_context("/?plugin_unique_identifier=p"),
            patch("services.plugin.catalog_gateway.DaemonCatalog.manifest", return_value=manifest),
        ):
            result = method(api, ParserPluginIdentifierQuery.model_validate({"plugin_unique_identifier": "p"}), CONTEXT)

        assert result == {"manifest": _expected_plugin_declaration_dump()}

    def test_daemon_error(self, app: Flask) -> None:
        api = PluginFetchManifestApi()
        method = unwrap(api.get)

        with (
            app.test_request_context("/?plugin_unique_identifier=p"),
            patch(
                "services.plugin.catalog_gateway.DaemonCatalog.manifest",
                side_effect=CatalogRequestError("error"),
            ),
        ):
            result = raised_error(
                lambda: method(
                    api, ParserPluginIdentifierQuery.model_validate({"plugin_unique_identifier": "p"}), CONTEXT
                )
            )
            assert result == ({"code": "plugin_error", "message": "error"}, 400)
