"""Tool provider credentials (API key) and the tools a workspace can use. OAuth credentials need the console."""

from __future__ import annotations

from collections.abc import Callable, Generator, Iterable, Sequence
from contextlib import contextmanager
from http import HTTPStatus
from typing import Final

from flask_restx import Resource
from werkzeug.exceptions import BadRequest

from constants.personal_access_token import PersonalAccessTokenPolicy
from controllers.common.fields import SimpleResultResponse
from controllers.common.rbac import RBACPermission
from controllers.openapi import openapi_ns
from controllers.openapi._contract import Effect, Example, Kind, endpoint, op_of
from controllers.openapi._errors import CredentialNotFound, CredentialOAuthOnly, ProviderNotFound
from controllers.openapi._i18n import localized
from controllers.openapi._models import (
    CredentialFormField,
    CredentialRef,
    CredentialWriteResponse,
    Hint,
    ToolCredentialCreatePayload,
    ToolCredentialUpdatePayload,
    ToolInputValue,
    ToolListQuery,
    ToolListResponse,
    ToolNodeTemplate,
    ToolParameterRow,
    ToolProviderDetailResponse,
    ToolRow,
    ToolSource,
)
from controllers.openapi._search import matches
from controllers.openapi.auth.context import Context
from controllers.openapi.auth.requirements import ADMIN_ROLES, WORKSPACE_READ_GUARDS, workspace_write_guards
from core.db.session_factory import session_factory
from core.tools.__base.tool import ToolParameter
from core.tools.entities.api_entities import ToolApiEntity, ToolProviderApiEntity
from core.tools.errors import ToolProviderNotFoundError
from extensions.ext_application_services import application_services
from services.tools.api_tools_manage_service import ApiToolManageService
from services.tools.builtin_contracts import (
    ApiKeyUnsupportedError,
    CredentialField,
    CredentialNotVisibleError,
    CredentialSummary,
    CredentialWriteError,
)
from services.tools.mcp_tools_manage_service import MCPToolManageService
from services.tools.workflow_tools_manage_service import WorkflowToolManageService

_PROVIDER_EXAMPLE: Final = "langgenius/tavily/tavily"
_PROVIDER_PATH: Final = "/workspaces/<string:workspace_id>/tool-providers/<path:provider>"


def _form(schemas: Sequence[CredentialField], language: str | None) -> list[CredentialFormField]:
    return [
        CredentialFormField.of(
            name=field.name,
            type=field.type,
            required=field.required,
            label=field.label,
            placeholder=field.placeholder,
            options=field.options,
            language=language,
        )
        for field in schemas
    ]


@contextmanager
def _credential_errors() -> Generator[None]:
    """Translate built-in application failures to the documented OpenAPI errors."""
    try:
        yield
    except ToolProviderNotFoundError as error:
        raise ProviderNotFound(str(error)) from error
    except CredentialNotVisibleError as error:
        raise CredentialNotFound() from error
    except ApiKeyUnsupportedError as error:
        raise CredentialOAuthOnly() from error
    except CredentialWriteError as error:
        raise BadRequest(str(error)) from error


def _write_response(credential: CredentialSummary) -> CredentialWriteResponse:
    return CredentialWriteResponse(id=credential.id, name=credential.name, active=credential.is_default)


def _mcp_providers(ctx: Context) -> list[ToolProviderApiEntity]:
    with session_factory.create_session() as session:
        return MCPToolManageService(session=session).list_providers(tenant_id=ctx.workspace.id, include_sensitive=False)


def _builtin_providers(ctx: Context) -> list[ToolProviderApiEntity]:
    """Use the admitted account and workspace when listing built-in tools."""
    identity = ctx.request_context
    return application_services().builtin_tools.catalog.list_builtin_tools(
        identity.account_id, identity.active_workspace_id
    )


_TOOL_SOURCES: Final[dict[ToolSource, Callable[[Context], list[ToolProviderApiEntity]]]] = {
    ToolSource.BUILTIN: _builtin_providers,
    ToolSource.WORKFLOW: lambda ctx: WorkflowToolManageService.list_tenant_workflow_tools(
        ctx.account.id, ctx.workspace.id
    ),
    ToolSource.API: lambda ctx: ApiToolManageService.list_api_tools(ctx.workspace.id),
    ToolSource.MCP: _mcp_providers,
}


def _inputs(parameters: Sequence[ToolParameter], form: ToolParameter.ToolParameterForm) -> dict[str, ToolInputValue]:
    return {p.name: ToolInputValue(value=p.default) for p in parameters if p.form == form}


def _parameter_row(parameter: ToolParameter, language: str | None) -> ToolParameterRow:
    return ToolParameterRow(
        name=parameter.name,
        label=localized(parameter.label, language),
        type=str(parameter.type),
        form=str(parameter.form),
        required=parameter.required,
        default=parameter.default,
        options=[option.value for option in parameter.options],
        min=parameter.min,
        max=parameter.max,
        llm_description=parameter.llm_description,
    )


def tool_row(provider: ToolProviderApiEntity, tool: ToolApiEntity, language: str | None) -> ToolRow:
    parameters = tool.parameters or []
    label = localized(tool.label, language) or tool.name
    return ToolRow(
        provider=provider.id,
        provider_type=str(provider.type),
        provider_label=localized(provider.label, language),
        configured=provider.is_team_authorization,
        name=tool.name,
        label=label,
        description=localized(tool.description, language),
        parameters=[_parameter_row(p, language) for p in parameters],
        node_data=ToolNodeTemplate(
            title=label,
            provider_type=str(provider.type),
            provider_id=provider.server_identifier or provider.id,
            provider_name=provider.name,
            plugin_id=provider.plugin_id or None,
            plugin_unique_identifier=provider.plugin_unique_identifier or None,
            tool_name=tool.name,
            tool_label=label,
            tool_parameters=_inputs(parameters, ToolParameter.ToolParameterForm.LLM),
            tool_configurations=_inputs(parameters, ToolParameter.ToolParameterForm.FORM),
        ),
    )


def tool_rows(
    providers: Iterable[ToolProviderApiEntity], *, words: str, provider: str | None, language: str | None
) -> list[ToolRow]:
    rows = [tool_row(p, tool, language) for p in providers if provider is None or p.id == provider for tool in p.tools]
    rows = [r for r in rows if matches(words, r.name, r.label, r.provider, r.provider_label)]
    return sorted(rows, key=lambda r: (r.provider, r.name))


@openapi_ns.route("/workspaces/<string:workspace_id>/tools")
class ToolsApi(Resource):
    @endpoint(
        op="get.tool",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.LIST,
        summary="Tools a workflow can call here, each with a ready tool node data",
        examples=(
            Example(title="Find GitHub tools", input={"query": "github"}),
            Example(title="Workflows published as tools", input={"provider_type": "workflow"}),
        ),
        requirements=WORKSPACE_READ_GUARDS,
        query=ToolListQuery,
        returns=(HTTPStatus.OK, ToolListResponse, "Tools"),
    )
    def get(self, ctx: Context, workspace_id: str, *, query: ToolListQuery):
        sources = [query.provider_type] if query.provider_type else list(ToolSource)
        providers = [p for source in sources for p in _TOOL_SOURCES[source](ctx)]
        rows = tool_rows(providers, words=query.query, provider=query.provider, language=ctx.account.interface_language)
        page = ToolListResponse.page_of(rows, query=query)
        unready = sorted({r.provider for r in page.data if not r.configured and r.provider_type == ToolSource.BUILTIN})
        page.hints = [
            Hint(
                summary="Set up this provider to use its tools",
                op=op_of(ToolProviderApi.get),
                input={"workspace_id": ctx.request_context.active_workspace_id, "provider": provider},
            )
            for provider in unready
        ]
        return page


@openapi_ns.route(_PROVIDER_PATH)
class ToolProviderApi(Resource):
    @endpoint(
        op="describe.tool_provider",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="One tool provider with its API-key form and saved credentials (names only)",
        examples=(Example(title="Tavily", input={"provider": _PROVIDER_EXAMPLE}),),
        requirements=WORKSPACE_READ_GUARDS,
        returns=(HTTPStatus.OK, ToolProviderDetailResponse, "Tool provider"),
    )
    def get(self, ctx: Context, workspace_id: str, provider: str):
        identity = ctx.request_context
        with _credential_errors():
            detail = application_services().builtin_tools.credentials.describe(identity, provider)
        language = ctx.account.interface_language
        form = _form(detail.capabilities.api_key_form, language)
        configured = detail.configured
        default = detail.default
        hints = (
            [
                Hint(
                    summary="Ask the user for these values, then save them",
                    op=op_of(ToolProviderCredentialsApi.post),
                    input={
                        "workspace_id": identity.active_workspace_id,
                        "provider": provider,
                        "credentials": None,
                    },
                    form=[field.model_dump() for field in form],
                )
            ]
            if form and not configured
            else []
        )
        hints.append(
            Hint(
                summary="List its tools",
                op=op_of(ToolsApi.get),
                input={"workspace_id": identity.active_workspace_id, "provider": provider},
            )
        )
        return ToolProviderDetailResponse(
            provider=provider,
            label=localized(detail.capabilities.label, language),
            configured=configured,
            credential_types=[str(t) for t in detail.capabilities.credential_types],
            credential_form=form,
            credentials=[CredentialRef(id=c.id, name=c.name) for c in detail.credentials],
            default_credential=CredentialRef(id=default.id, name=default.name) if default else None,
            hints=hints,
        )


@openapi_ns.route(f"{_PROVIDER_PATH}/credentials")
class ToolProviderCredentialsApi(Resource):
    @endpoint(
        op="create.tool_provider.credential",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Save an API-key credential for a tool provider; the provider checks it first",
        examples=(
            Example(
                title="Save a Tavily key (pass credentials with @-)",
                input={"provider": _PROVIDER_EXAMPLE, "credentials": {"tavily_api_key": "<from the user>"}},
            ),
        ),
        requirements=workspace_write_guards(RBACPermission.CREDENTIAL_CREATE, roles=ADMIN_ROLES),
        body=ToolCredentialCreatePayload,
        returns=(HTTPStatus.CREATED, CredentialWriteResponse, "Credential saved"),
    )
    def post(self, ctx: Context, workspace_id: str, provider: str, *, body: ToolCredentialCreatePayload):
        with _credential_errors():
            saved = application_services().builtin_tools.credentials.create_api_key(
                ctx.request_context, provider, body.credentials, body.name
            )
        return _write_response(saved), HTTPStatus.CREATED


@openapi_ns.route(f"{_PROVIDER_PATH}/credentials/<string:credential_id>")
class ToolProviderCredentialApi(Resource):
    @endpoint(
        op="set.tool_provider.credential",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Replace a saved tool provider credential",
        examples=(
            Example(
                title="Rotate the key",
                input={
                    "provider": _PROVIDER_EXAMPLE,
                    "credential_id": "<credential_id>",
                    "credentials": {"tavily_api_key": "<from the user>"},
                },
            ),
        ),
        requirements=workspace_write_guards(RBACPermission.CREDENTIAL_MANAGE, roles=ADMIN_ROLES),
        body=ToolCredentialUpdatePayload,
        returns=(HTTPStatus.OK, CredentialWriteResponse, "Credential replaced"),
    )
    def patch(
        self, ctx: Context, workspace_id: str, provider: str, credential_id: str, *, body: ToolCredentialUpdatePayload
    ):
        with _credential_errors():
            saved = application_services().builtin_tools.credentials.replace_api_key(
                ctx.request_context, provider, credential_id, body.credentials, body.name
            )
        return _write_response(saved)

    @endpoint(
        op="delete.tool_provider.credential",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        effect=Effect.DESTRUCTIVE,
        summary="Delete a saved tool provider credential",
        examples=(
            Example(
                title="Remove a key",
                input={"provider": _PROVIDER_EXAMPLE, "credential_id": "<credential_id>"},
            ),
        ),
        requirements=workspace_write_guards(RBACPermission.CREDENTIAL_MANAGE, roles=ADMIN_ROLES),
        returns=(HTTPStatus.OK, SimpleResultResponse, "Credential deleted"),
    )
    def delete(self, ctx: Context, workspace_id: str, provider: str, credential_id: str):
        """Delete a saved tool provider credential.

        Answers 404 when `credential_id` is not among the provider's saved
        credentials in this workspace.
        """
        with _credential_errors():
            application_services().builtin_tools.credentials.delete_visible(
                ctx.request_context, provider, credential_id
            )
        return SimpleResultResponse(result="success")
