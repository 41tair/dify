import logging
from collections.abc import Callable

from core.tools.tool_manager import ToolManager
from runtime_contracts.tools.api import ToolProviderTypeApiLiteral
from runtime_contracts.tools.providers import ToolProviderApiEntity
from services.tools.api_tools_manage_service import ApiToolManageService
from services.tools.tools_transform_service import ToolTransformService
from services.tools.workflow_tools_manage_service import WorkflowToolManageService

logger = logging.getLogger(__name__)


class ToolCommonService:
    def __init__(
        self,
        api_tools: ApiToolManageService,
        workflow_tools: WorkflowToolManageService,
        mcp_catalog: Callable[[str], list[ToolProviderApiEntity]],
    ) -> None:
        """Bind scoped readers for the mixed catalogue. Neither reader retains a session."""
        self._api_tools = api_tools
        self._mcp_catalog = mcp_catalog
        self._workflow_tools = workflow_tools

    def list_tool_providers(self, tenant_id: str, typ: ToolProviderTypeApiLiteral | None = None):
        """
        list tool providers

        :return: the list of tool providers
        """
        api_providers = self._api_tools.catalog_entries(tenant_id) if not typ or typ == "api" else []
        mcp_providers = self._mcp_catalog(tenant_id) if not typ or typ == "mcp" else []
        workflow_providers = (
            self._workflow_tools.catalog_entries(tenant_id, include_tool=False) if not typ or typ == "workflow" else []
        )
        providers = ToolManager.list_providers_from_api(
            tenant_id,
            typ,
            api_providers=api_providers,
            workflow_providers=workflow_providers,
            mcp_providers=mcp_providers,
        )

        # add icon
        for provider in providers:
            ToolTransformService.repack_provider(tenant_id=tenant_id, provider=provider)

        result = [provider.to_dict() for provider in providers]

        return result
