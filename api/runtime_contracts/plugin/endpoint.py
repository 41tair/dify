from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from core.plugin.entities.base import BasePluginEntity
from runtime_contracts.provider_entities import ProviderConfig


class EndpointDeclaration(BaseModel):
    """
    declaration of an endpoint
    """

    path: str
    method: str
    hidden: bool = Field(default=False)


class EndpointProviderDeclaration(BaseModel):
    """
    declaration of an endpoint group
    """

    settings: list[ProviderConfig] = Field(default_factory=list)
    endpoints: list[EndpointDeclaration] | None = Field(default_factory=list[EndpointDeclaration])


class EndpointEntity(BasePluginEntity):
    """
    entity of an endpoint
    """

    # TODO: Confirm daemon masks secret-input settings before endpoint list responses expose them.
    settings: dict[str, Any]
    tenant_id: str
    plugin_id: str
    expired_at: datetime
    declaration: EndpointProviderDeclaration = Field(default_factory=EndpointProviderDeclaration)


class EndpointEntityWithInstance(EndpointEntity):
    name: str
    enabled: bool
    url: str
    hook_id: str
