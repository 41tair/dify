"""Workspace endpoint commands and queries provided by the plugin daemon."""

from collections.abc import Sequence
from typing import Any, Literal, Protocol

from runtime_contracts.plugin.endpoint import EndpointEntityWithInstance


class EndpointService(Protocol):
    """Use the admitted tenant and actor for every endpoint operation."""

    def create_endpoint(
        self, tenant_id: str, user_id: str, plugin_unique_identifier: str, name: str, settings: dict[str, Any]
    ) -> Literal[True]: ...

    def list_endpoints(
        self, tenant_id: str, user_id: str, page: int, page_size: int
    ) -> Sequence[EndpointEntityWithInstance]: ...

    def list_endpoints_for_single_plugin(
        self, tenant_id: str, user_id: str, plugin_id: str, page: int, page_size: int
    ) -> Sequence[EndpointEntityWithInstance]: ...

    def update_endpoint(
        self, tenant_id: str, user_id: str, endpoint_id: str, name: str, settings: dict[str, Any]
    ) -> Literal[True]: ...

    def delete_endpoint(self, tenant_id: str, user_id: str, endpoint_id: str) -> Literal[True]: ...

    def enable_endpoint(self, tenant_id: str, user_id: str, endpoint_id: str) -> Literal[True]: ...

    def disable_endpoint(self, tenant_id: str, user_id: str, endpoint_id: str) -> Literal[True]: ...
