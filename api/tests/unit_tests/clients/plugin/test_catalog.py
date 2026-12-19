import httpx
import pytest
from pytest_mock import MockerFixture

from clients.plugin.catalog import PluginCatalogClient
from core.plugin.entities.plugin import PluginCategory


class TestPluginCatalogClient:
    def test_extract_asset_success(self, mocker: MockerFixture) -> None:
        manager = PluginCatalogClient()
        response = httpx.Response(status_code=200, content=b"file-content")
        request_mock = mocker.patch.object(manager, "_request", return_value=response)

        result = manager.extract_asset("tenant-1", "org/plugin:1", "README.md")

        assert result == b"file-content"
        request_mock.assert_called_once_with(
            method="GET",
            path="plugin/tenant-1/extract-asset/",
            params={
                "plugin_unique_identifier": "org/plugin:1",
                "file_path": "README.md",
            },
        )

    def test_extract_asset_not_found_raises(self, mocker: MockerFixture) -> None:
        manager = PluginCatalogClient()
        mocker.patch.object(
            manager,
            "_request",
            return_value=httpx.Response(status_code=404, content=b""),
        )

        with pytest.raises(ValueError, match="can not found asset org/plugin:1, 404"):
            manager.extract_asset("tenant-1", "org/plugin:1", "README.md")


def test_daemon_catalog_preserves_filters_pagination_and_language() -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        payloads: dict[str, dict[str, object]] = {
            "management/list": {"list": list[object](), "total": 43},
            "management/tool/list": {"list": list[object](), "has_more": True},
            "management/installation/ids": {"plugin_ids": ["org/tool"]},
            "management/fetch/readme": {"language": "zh_Hans", "content": "说明"},
        }
        key = request.url.path.split("/plugin/tenant/")[1]
        return httpx.Response(200, json={"code": 0, "message": "", "data": payloads[key]})

    with httpx.Client(transport=httpx.MockTransport(handle)) as http:
        client = PluginCatalogClient(httpx_client=http)
        assert client.list_plugins_with_total("tenant", 2, 10).total == 43
        assert client.list_plugins_by_category(
            "tenant", PluginCategory.Tool, 2, 10, query="Weather", tags=["one", "two"], language="zh_Hans"
        ).has_more
        assert client.list_installed_plugin_ids("tenant", PluginCategory.Tool) == ["org/tool"]
        assert client.fetch_plugin_readme("tenant", "org/tool:1", "zh_Hans") == "说明"
    assert dict(requests[0].url.params) == {"page": "2", "page_size": "10", "response_type": "paged"}
    assert requests[1].url.params.get_list("tags") == ["one", "two"]
    assert requests[1].url.params["query"] == "Weather"
    assert requests[1].url.params["language"] == "zh_Hans"
    assert requests[2].url.params["category"] == "tool"
    assert requests[3].url.params["language"] == "zh_Hans"
