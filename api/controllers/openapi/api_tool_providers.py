"""API tool providers — OpenAPI-schema-backed custom tool providers of a workspace."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from http import HTTPStatus
from typing import Final

from flask import request
from flask_restx import Resource
from werkzeug.exceptions import BadRequest

from constants.personal_access_token import PersonalAccessTokenPolicy
from controllers.common.fields import SimpleResultResponse
from controllers.common.rbac import RBACPermission
from controllers.openapi import openapi_ns
from controllers.openapi._contract import Effect, Example, Kind, endpoint
from controllers.openapi._errors import ProviderNotFound
from controllers.openapi._models import (
    ApiToolProviderListQuery,
    ApiToolProviderListResponse,
    ApiToolProviderPayload,
    ApiToolProviderResponse,
    ApiToolProviderRow,
    ToolEmojiIcon,
)
from controllers.openapi.auth.context import Context
from controllers.openapi.auth.requirements import ADMIN_ROLES, WORKSPACE_READ_GUARDS, workspace_write_guards
from core.tools.entities.api_entities import ToolProviderApiEntity
from extensions.ext_application_services import application_services
from services.tools.api_contracts import ApiToolProviderNotFoundError
from services.tools.api_tools_manage_service import ApiProviderMissingError, ApiToolManageService

_COLLECTION: Final = "/workspaces/<string:workspace_id>/api-tool-providers"
_ITEM: Final = f"{_COLLECTION}/<string:provider_name>"

_MANAGE: Final = workspace_write_guards(RBACPermission.TOOL_MANAGE, roles=ADMIN_ROLES)


def _api_tools() -> ApiToolManageService:
    """Pass the schema environment to this request's tool service."""
    return application_services().api_tools(request.headers.get("X-Request-Env"))


@contextmanager
def _api_tool_errors() -> Generator[None]:
    """Map service errors to OpenAPI errors: a missing provider answers 404, every other
    service `ValueError` (duplicate names, invalid schemas or credentials) answers 400."""
    try:
        yield
    except (ApiProviderMissingError, ApiToolProviderNotFoundError) as error:
        raise ProviderNotFound(str(error)) from error
    except ValueError as error:
        raise BadRequest(str(error)) from error


def _describe(ctx: Context, provider_name: str) -> ApiToolProviderResponse:
    identity = ctx.request_context
    with _api_tool_errors():
        provider = _api_tools().get_api_tool_provider(identity.account_id, identity.active_workspace_id, provider_name)
    return ApiToolProviderResponse(
        name=provider_name,
        icon=ToolEmojiIcon.model_validate(provider["icon"]),
        schema_type=provider["schema_type"],
        schema_=provider["schema"],
        credentials=dict(provider["credentials"]),
        privacy_policy=provider["privacy_policy"],
        custom_disclaimer=provider["custom_disclaimer"],
        labels=list(provider["labels"]),
        tools=[tool.operation_id or "default_tool" for tool in provider["tools"]],
        description=provider["description"],
    )


def _row(provider: ToolProviderApiEntity) -> ApiToolProviderRow:
    return ApiToolProviderRow(
        name=provider.name,
        icon=dict(provider.icon) if isinstance(provider.icon, dict) else provider.icon,
        description=provider.description.en_US or None,
        labels=list(provider.labels),
        tools=[tool.name for tool in provider.tools],
    )


@openapi_ns.route(_COLLECTION)
class ApiToolProvidersApi(Resource):
    @endpoint(
        op="get.api_tool_provider",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.LIST,
        summary="API tool providers of the workspace",
        examples=(Example(title="List API tool providers", input={"page": 1, "limit": 20}),),
        requirements=WORKSPACE_READ_GUARDS,
        query=ApiToolProviderListQuery,
        returns=(HTTPStatus.OK, ApiToolProviderListResponse, "API tool providers"),
    )
    def get(self, ctx: Context, workspace_id: str, *, query: ApiToolProviderListQuery):
        """List the workspace's API tool providers, one page at a time.

        Every entry carries the provider name, icon, description, labels, and
        the names of the tools its schema defines — never credential values.
        """
        identity = ctx.request_context
        rows = [_row(provider) for provider in _api_tools().list_api_tools(identity.active_workspace_id)]
        return ApiToolProviderListResponse.page_of(rows, query=query)

    @endpoint(
        op="create.api_tool_provider",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Add an API tool provider",
        examples=(
            Example(
                title="A weather API",
                input={
                    "name": "weather",
                    "icon": {"background": "#252525", "content": "\U0001f324"},
                    "credentials": {"auth_type": "none"},
                    "schema_type": "openapi",
                    "schema": "<openapi schema>",
                },
            ),
        ),
        requirements=_MANAGE,
        body=ApiToolProviderPayload,
        returns=(HTTPStatus.CREATED, ApiToolProviderResponse, "Provider created"),
    )
    def post(self, ctx: Context, workspace_id: str, *, body: ApiToolProviderPayload):
        """Add an API tool provider.

        `schema` is an OpenAPI schema of `schema_type` that defines the
        provider's tools; `credentials` configures how calls authenticate.
        Answers 400 for a duplicate name, an invalid schema, or invalid
        credentials. The response masks credential values.
        """
        identity = ctx.request_context
        name = body.name.strip()
        with _api_tool_errors():
            _api_tools().create_api_tool_provider(
                identity.account_id,
                identity.active_workspace_id,
                name,
                body.icon.model_dump(mode="json"),
                body.credentials,
                body.schema_type,
                body.schema_,
                body.privacy_policy or "",
                body.custom_disclaimer or "",
                body.labels or [],
            )
        return _describe(ctx, name), HTTPStatus.CREATED


@openapi_ns.route(_ITEM)
class ApiToolProviderApi(Resource):
    @endpoint(
        op="describe.api_tool_provider",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="One API tool provider",
        examples=(Example(title="The weather provider", input={"provider_name": "weather"}),),
        requirements=WORKSPACE_READ_GUARDS,
        returns=(HTTPStatus.OK, ApiToolProviderResponse, "API tool provider"),
    )
    def get(self, ctx: Context, workspace_id: str, provider_name: str):
        """Read one API tool provider.

        `credentials` echoes back with secret values masked. Answers 404 when
        `provider_name` names no provider.
        """
        return _describe(ctx, provider_name)

    @endpoint(
        op="set.api_tool_provider",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Replace an API tool provider",
        examples=(
            Example(
                title="Replace the weather provider",
                input={
                    "provider_name": "weather",
                    "name": "weather-v2",
                    "icon": {"background": "#252525", "content": "\U0001f324"},
                    "credentials": {"auth_type": "none"},
                    "schema_type": "openapi",
                    "schema": "<openapi schema>",
                },
            ),
        ),
        requirements=_MANAGE,
        body=ApiToolProviderPayload,
        returns=(HTTPStatus.OK, ApiToolProviderResponse, "Provider replaced"),
    )
    def put(self, ctx: Context, workspace_id: str, provider_name: str, *, body: ApiToolProviderPayload):
        """Replace an API tool provider.

        Full replace: the stored icon, schema, credentials, disclaimer, and
        labels become the request's. A body `name` different from
        `provider_name` renames the provider. Answers 404 when `provider_name`
        names no provider and 400 for invalid input.
        """
        identity = ctx.request_context
        name = body.name.strip()
        with _api_tool_errors():
            _api_tools().update_api_tool_provider(
                identity.account_id,
                identity.active_workspace_id,
                name,
                provider_name,
                body.icon.model_dump(mode="json"),
                body.credentials,
                body.schema_type,
                body.schema_,
                body.privacy_policy,
                body.custom_disclaimer or "",
                body.labels or [],
            )
        return _describe(ctx, name)

    @endpoint(
        op="delete.api_tool_provider",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        effect=Effect.DESTRUCTIVE,
        summary="Delete an API tool provider",
        examples=(Example(title="Remove the weather provider", input={"provider_name": "weather"}),),
        requirements=_MANAGE,
        returns=(HTTPStatus.OK, SimpleResultResponse, "Provider deleted"),
    )
    def delete(self, ctx: Context, workspace_id: str, provider_name: str):
        """Delete an API tool provider.

        Apps that used the provider's tools lose them; the credential is gone
        for good. Answers 404 when `provider_name` names no provider.
        """
        identity = ctx.request_context
        with _api_tool_errors():
            _api_tools().delete_api_tool_provider(identity.account_id, identity.active_workspace_id, provider_name)
        return SimpleResultResponse(result="success")
