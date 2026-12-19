from collections.abc import Callable
from dataclasses import replace
from unittest.mock import patch

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from controllers.openapi._models import MarketplacePluginQuery, PluginListQuery
from extensions.ext_application_services import ApplicationServices
from models.account import Account
from services.plugin.catalog_contracts import InstalledPlugin
from services.plugin.catalog_gateway import DaemonCatalog
from services.plugin.catalog_service import PluginCatalogService
from tests.unit_tests.controllers.openapi.conftest import AdmittedWorld

TOOL = InstalledPlugin(
    plugin_id="org/example",
    installation_id="installed",
    identifier="org/example:1",
    category="tool",
    label={"en_US": "Example", "zh_Hans": "示例"},
    version="1",
    source="github",
    model_provider=None,
    tool_provider="org/example/tools",
)


@pytest.mark.parametrize("query", [MarketplacePluginQuery, PluginListQuery])
def test_catalog_queries_publish_the_same_plugin_categories(
    query: type[MarketplacePluginQuery | PluginListQuery],
) -> None:
    assert query.model_json_schema()["$defs"]["PluginCategory"]["enum"] == [
        "tool",
        "model",
        "extension",
        "agent-strategy",
        "datasource",
        "trigger",
    ]


@pytest.mark.parametrize(("language", "expected"), [(None, "Example"), ("zh-Hans", "示例")])
def test_filter_before_looking_up_versions(
    admitted_bearer: AdmittedWorld,
    application_service_graph: ApplicationServices,
    sqlite_session: Session,
    language: str | None,
    expected: str,
) -> None:
    world = admitted_bearer
    account = sqlite_session.scalars(select(Account).where(Account.email == "caller@example.com")).one()
    account.interface_language = language
    sqlite_session.commit()
    model = replace(TOOL, plugin_id="org/model", category="model")
    with (
        patch("controllers.openapi.plugin_catalog.application_services", return_value=application_service_graph),
        patch.object(DaemonCatalog, "installed", return_value=[model, TOOL]) as installed,
        patch.object(PluginCatalogService, "list_latest_versions", return_value={}) as versions,
    ):
        response = world.client.get(
            f"/openapi/v1/workspaces/{world.workspace_id}/plugins?category=tool", headers=world.headers
        )
    assert response.status_code == 200, response.json
    payload = response.json
    assert payload is not None
    installed.assert_called_once_with(world.workspace_id)
    versions.assert_called_once_with(["org/example"])
    (row,) = payload["data"]
    assert row["source"] == "github"
    assert row["label"] == expected
    assert row["provides"]["tool_provider"] == "org/example/tools"


@pytest.mark.parametrize("state", ["disabled", "malformed", "available"])
def test_marketplace_only_reads_installed_state_after_a_successful_search(
    admitted_bearer: AdmittedWorld,
    application_service_graph: ApplicationServices,
    config_overrides: Callable[..., None],
    state: str,
) -> None:
    config_overrides(MARKETPLACE_ENABLED=state != "disabled")
    world = admitted_bearer
    item = {
        "plugin_id": "org/example",
        "latest_version": "2",
        "latest_package_identifier": "org/example:2",
        "category": "tool",
        "label": {"en_US": "Example"},
        "brief": {"en_US": "Tools"},
        "install_count": 5,
        "verification": {"authorized_category": "partner"},
    }
    body = {"data": {"plugins": [item], "total": 10}} if state == "available" else {}
    upstream = httpx.Response(200, json=body, request=httpx.Request("POST", "https://example.com"))
    with (
        patch("controllers.openapi.plugin_catalog.application_services", return_value=application_service_graph),
        patch.object(DaemonCatalog, "installed", return_value=[TOOL]) as installed,
        patch("services.plugin.catalog_marketplace.ssrf_proxy.post", return_value=upstream) as post,
    ):
        response = world.client.get(
            f"/openapi/v1/workspaces/{world.workspace_id}/marketplace/plugins?category=tool&query=foo&page=2&limit=3",
            headers=world.headers,
        )
    if state == "disabled":
        post.assert_not_called()
    else:
        assert post.call_args.kwargs["json"] == {
            "page": 2,
            "page_size": 3,
            "query": "foo",
            "category": "tool",
            "sort_by": "install_count",
            "sort_order": "DESC",
            "tags": [],
            "exclude": [],
            "type": "plugin",
        }
    if state != "available":
        assert response.status_code == 503, response.json
        installed.assert_not_called()
        return
    assert response.status_code == 200, response.json
    payload = response.json
    assert payload is not None
    installed.assert_called_once_with(world.workspace_id)
    assert payload["total"] == 10
    assert payload["has_more"]
    (row,) = payload["data"]
    assert row["installed"]
    assert row["installed_version"] == "1"
    assert row["version"] == "2"
    assert row["authorized_category"] == "partner"
