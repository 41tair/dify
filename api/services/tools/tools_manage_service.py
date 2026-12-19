import logging

from core.tools.entities.api_entities import ToolProviderTypeApiLiteral
from core.tools.tool_manager import ToolManager
from services.tools.api_tools_manage_service import ApiToolManageService
from services.tools.tools_transform_service import ToolTransformService

logger = logging.getLogger(__name__)


class ToolCommonService:
    def __init__(self, api_tools: ApiToolManageService) -> None:
        self._api_tools = api_tools

    def list_tool_providers(self, tenant_id: str, typ: ToolProviderTypeApiLiteral | None = None):
        """
        list tool providers

        :return: the list of tool providers
        """
        api_providers = self._api_tools.catalog_entries(tenant_id) if not typ or typ == "api" else []
        providers = ToolManager.list_providers_from_api(tenant_id, typ, api_providers=api_providers)

        # add icon
        for provider in providers:
            ToolTransformService.repack_provider(tenant_id=tenant_id, provider=provider)

        result = [provider.to_dict() for provider in providers]

        return result
