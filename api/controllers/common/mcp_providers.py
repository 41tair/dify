"""Map parsed Console and OpenAPI provider payloads to common write inputs."""

from typing import Protocol

from runtime_contracts.mcp.provider import MCPAuthentication, MCPConfiguration
from services.tools.mcp_providers import ProviderInput


class ProviderPayload(Protocol):
    server_url: str
    name: str
    icon: str
    icon_type: str
    icon_background: str
    server_identifier: str
    configuration: MCPConfiguration | None
    headers: dict[str, str] | None
    authentication: MCPAuthentication | None


def provider_input(body: ProviderPayload) -> ProviderInput:
    """Apply the existing defaults after route-specific validation, leaving identity policy to the service."""
    return ProviderInput(
        server_url=body.server_url,
        name=body.name,
        icon=body.icon,
        icon_type=body.icon_type,
        icon_background=body.icon_background,
        server_identifier=body.server_identifier,
        configuration=body.configuration or MCPConfiguration(),
        headers=body.headers or {},
        authentication=body.authentication,
    )
