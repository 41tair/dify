from unittest.mock import MagicMock, patch

from services.tools.tools_manage_service import ToolCommonService


class TestToolCommonService:
    @patch("services.tools.tools_manage_service.ToolTransformService")
    @patch("services.tools.tools_manage_service.ToolManager")
    def test_list_tool_providers_transforms_and_returns(
        self, mock_manager: MagicMock, mock_transform: MagicMock
    ) -> None:
        mock_provider1 = MagicMock()
        mock_provider1.to_dict.return_value = {"name": "provider1"}
        mock_provider2 = MagicMock()
        mock_provider2.to_dict.return_value = {"name": "provider2"}
        mock_manager.list_providers_from_api.return_value = [mock_provider1, mock_provider2]

        api_tools = MagicMock()
        workflow_tools = MagicMock()
        mcp_catalog = MagicMock()
        result = ToolCommonService(api_tools, workflow_tools, mcp_catalog).list_tool_providers("tenant-1")

        mock_manager.list_providers_from_api.assert_called_once_with(
            "tenant-1",
            None,
            api_providers=api_tools.catalog_entries.return_value,
            workflow_providers=workflow_tools.catalog_entries.return_value,
            mcp_providers=mcp_catalog.return_value,
        )
        mcp_catalog.assert_called_once_with("tenant-1")
        api_tools.catalog_entries.assert_called_once_with("tenant-1")
        assert mock_transform.repack_provider.call_count == 2
        assert result == [{"name": "provider1"}, {"name": "provider2"}]

    @patch("services.tools.tools_manage_service.ToolTransformService")
    @patch("services.tools.tools_manage_service.ToolManager")
    def test_list_tool_providers_with_type_filter(self, mock_manager: MagicMock, mock_transform: MagicMock) -> None:
        providers: list[object] = []
        mock_manager.list_providers_from_api.return_value = providers

        api_tools = MagicMock()
        workflow_tools = MagicMock()
        mcp_catalog = MagicMock()
        result = ToolCommonService(api_tools, workflow_tools, mcp_catalog).list_tool_providers(
            "tenant-1", typ="builtin"
        )

        mock_manager.list_providers_from_api.assert_called_once_with(
            "tenant-1", "builtin", api_providers=[], workflow_providers=[], mcp_providers=[]
        )
        api_tools.catalog_entries.assert_not_called()
        workflow_tools.catalog_entries.assert_not_called()
        mcp_catalog.assert_not_called()
        assert result == []

    @patch("services.tools.tools_manage_service.ToolTransformService")
    @patch("services.tools.tools_manage_service.ToolManager")
    def test_list_tool_providers_empty(self, mock_manager: MagicMock, mock_transform: MagicMock) -> None:
        providers: list[object] = []
        mock_manager.list_providers_from_api.return_value = providers

        result = ToolCommonService(MagicMock(), MagicMock(), MagicMock()).list_tool_providers("t")

        assert result == []
        mock_transform.repack_provider.assert_not_called()
