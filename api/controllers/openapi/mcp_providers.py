"""MCP providers — remote MCP servers a workspace calls tools from."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from http import HTTPStatus
from typing import Final
from uuid import UUID

from flask_restx import Resource
from werkzeug.exceptions import BadRequest

from constants.oauth_bearer import Scope
from constants.personal_access_token import PersonalAccessTokenPolicy
from controllers.common.fields import SimpleResultResponse
from controllers.common.mcp_providers import provider_input
from controllers.common.rbac import RBACPermission
from controllers.openapi import openapi_ns
from controllers.openapi._contract import Example, Kind, endpoint
from controllers.openapi._errors import ProviderNotFound
from controllers.openapi._models import McpProviderPayload, McpProviderResponse
from controllers.openapi.auth.requirements import WORKSPACE_READ_GUARDS, workspace_write_guards
from extensions.ext_application_services import application_services
from machinery.context import RequestContext
from services.tools.mcp_providers import ProviderKey, ProviderNotFoundError

_COLLECTION: Final = "/workspaces/<string:workspace_id>/mcp-providers"
_ITEM: Final = f"{_COLLECTION}/<string:provider_id>"

# The console gates MCP writes on MCP_MANAGE alone, with no workspace-role gate.
_MANAGE: Final = workspace_write_guards(RBACPermission.MCP_MANAGE, roles=None)


@contextmanager
def _mcp_errors() -> Generator[None]:
    """Hide malformed and missing IDs as 404 and preserve validation failures as 400."""
    try:
        yield
    except ProviderNotFoundError as error:
        raise ProviderNotFound(str(error)) from error
    except ValueError as error:
        raise BadRequest(str(error)) from error


def _provider_key(ctx: RequestContext, provider_id: str) -> ProviderKey:
    """Preserve the former catalogue's exact UUID comparison even on databases that normalize input."""
    try:
        canonical = str(UUID(provider_id))
    except (ValueError, TypeError, AttributeError) as error:
        raise ProviderNotFound(f"expected a valid UUID, but got: {provider_id}") from error
    if canonical != provider_id:
        raise ProviderNotFound("MCP tool not found")
    return ProviderKey(ctx.active_workspace_id, provider_id)


def _describe(key: ProviderKey) -> McpProviderResponse:
    """Project the scoped, masked provider without exposing credentials or full tool definitions."""
    with _mcp_errors():
        entity = application_services().mcp_providers.describe(key)
    return McpProviderResponse(
        id=entity.id,
        name=entity.name,
        icon=dict(entity.icon) if isinstance(entity.icon, dict) else entity.icon,
        server_url=entity.server_url,
        server_identifier=entity.server_identifier,
        masked_headers=entity.masked_headers,
        authentication=entity.authentication,
        is_team_authorization=entity.is_team_authorization,
        is_dynamic_registration=entity.is_dynamic_registration,
        configuration=entity.configuration,
        identity_mode=entity.identity_mode,
        updated_at=entity.updated_at,
        tools=[tool.name for tool in entity.tools],
    )


@openapi_ns.route(_COLLECTION)
class McpProvidersApi(Resource):
    @endpoint(
        context="workspace",
        op="create.mcp_provider",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Add an MCP provider",
        examples=(
            Example(
                title="A fetch server",
                input={
                    "server_url": "https://mcp.example.com/sse",
                    "name": "fetch",
                    "icon": "\U0001f310",
                    "icon_type": "emoji",
                    "server_identifier": "fetch",
                },
            ),
        ),
        requirements=_MANAGE,
        body=McpProviderPayload,
        returns=(HTTPStatus.CREATED, McpProviderResponse, "Provider created"),
    )
    def post(self, ctx: RequestContext, workspace_id: str, *, body: McpProviderPayload):
        """Add an MCP provider.

        The provider is saved with user-identity forwarding off, then the API
        makes a best-effort connection to fetch the server's tools; a server
        that cannot be reached yet still answers 201, just without tools.
        Answers 400 for an invalid URL or a duplicate name, identifier, or
        server URL.
        """
        with _mcp_errors():
            saved = application_services().mcp_providers.create(
                ctx.active_workspace_id, ctx.account_id, provider_input(body), None
            )
        return _describe(ProviderKey(ctx.active_workspace_id, saved.id)), HTTPStatus.CREATED


@openapi_ns.route(_ITEM)
class McpProviderApi(Resource):
    @endpoint(
        context="workspace",
        op="describe.mcp_provider",
        grant_scope=Scope.OPENAPI_WRITE,
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="One MCP provider",
        examples=(Example(title="The fetch provider", input={"provider_id": "<provider_id>"}),),
        requirements=WORKSPACE_READ_GUARDS,
        returns=(HTTPStatus.OK, McpProviderResponse, "MCP provider"),
    )
    def get(self, ctx: RequestContext, workspace_id: str, provider_id: str):
        """Read one MCP provider.

        `server_url`, headers, and `authentication` echo back masked.
        `is_team_authorization` is true once the workspace authorized the
        provider through OAuth, which this API does not drive. Answers 404
        when `provider_id` names no provider.
        """
        return _describe(_provider_key(ctx, provider_id))

    @endpoint(
        context="workspace",
        op="set.mcp_provider",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Replace an MCP provider",
        examples=(
            Example(
                title="Move the fetch provider",
                input={
                    "provider_id": "<provider_id>",
                    "server_url": "https://mcp2.example.com/sse",
                    "name": "fetch",
                    "icon": "\U0001f310",
                    "icon_type": "emoji",
                    "server_identifier": "fetch",
                },
            ),
        ),
        requirements=_MANAGE,
        body=McpProviderPayload,
        returns=(HTTPStatus.OK, McpProviderResponse, "Provider updated"),
    )
    def put(self, ctx: RequestContext, workspace_id: str, provider_id: str, *, body: McpProviderPayload):
        """Replace an MCP provider.

        The request's URL is validated against the server before anything is
        stored; the provider keeps its existing identity-forwarding mode.
        Answers 404 when `provider_id` names no provider and 400 for an
        invalid URL or conflicting name, identifier, or server URL.
        """
        key = _provider_key(ctx, provider_id)
        with _mcp_errors():
            application_services().mcp_providers.update(key, provider_input(body), requested=None, console=False)
        return _describe(key)

    @endpoint(
        context="workspace",
        op="delete.mcp_provider",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Delete an MCP provider",
        examples=(Example(title="Remove the fetch provider", input={"provider_id": "<provider_id>"}),),
        requirements=_MANAGE,
        returns=(HTTPStatus.OK, SimpleResultResponse, "Provider deleted"),
    )
    def delete(self, ctx: RequestContext, workspace_id: str, provider_id: str):
        """Delete an MCP provider.

        Apps that used the provider's tools lose them. Answers 404 when
        `provider_id` names no provider.
        """
        with _mcp_errors():
            application_services().mcp_providers.delete(_provider_key(ctx, provider_id))
        return SimpleResultResponse(result="success")


@openapi_ns.route(f"{_ITEM}:refresh")
class McpProviderRefreshApi(Resource):
    @endpoint(
        context="workspace",
        op="refresh.mcp_provider",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Fetch the provider's tools again",
        examples=(Example(title="Refresh the fetch provider", input={"provider_id": "<provider_id>"}),),
        requirements=_MANAGE,
        returns=(HTTPStatus.OK, McpProviderResponse, "Provider refreshed"),
    )
    def post(self, ctx: RequestContext, workspace_id: str, provider_id: str):
        """Fetch the provider's tools again from its server.

        Reconnects to the stored server URL and replaces the cached tool
        list; the response reports the result. Answers 404 when `provider_id`
        names no provider.
        """
        key = _provider_key(ctx, provider_id)
        with _mcp_errors():
            application_services().mcp_providers.refresh(key)
        return _describe(key)
