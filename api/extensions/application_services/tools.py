"""Compose built-in tool management and workflow credential resolution."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy.orm import Session, sessionmaker

from clients.plugin.oauth import OAuthHandler
from configs import dify_config
from core.db.session_factory import get_session_maker
from core.plugin.entities.plugin_daemon import CredentialType
from core.tools.builtin_tool.provider import BuiltinToolProviderController
from extensions.ext_redis import RedisClientWrapper, redis_client
from repositories.credentials.builtin_tools import BuiltinCredentialRepository
from repositories.credentials.query_repository import CredentialQueryRepository
from repositories.credentials.tool_oauth import ToolOAuthClientRepository
from repositories.tools.mcp_providers import MCPProviders
from services.credentials.redis_refresh_lock import RedisCredentialRefreshLock
from services.credentials.tool_runtime import ToolCredentialService
from services.credentials.tool_runtime_adapters import ProviderToolCredentialRuntime
from services.plugin.oauth_service import OAuthProxyService
from services.tools.builtin_credentials import BuiltinToolCredentials
from services.tools.oauth import ToolOAuthService

if TYPE_CHECKING:
    from services.tools.api_tools_manage_service import ApiToolManageService
    from services.tools.builtin_tools_manage_service import BuiltinToolManageService
    from services.tools.tools_manage_service import ToolCommonService
    from services.tools.workflow_tools_manage_service import WorkflowToolManageService


def resolve_tool_credentials(
    *, controller: BuiltinToolProviderController, provider_id: str, workspace_id: str, credential_id: str | None
) -> tuple[Mapping[str, object], CredentialType, str]:
    from services.tools.builtin_tools_manage_service import BuiltinToolManageService

    factory = get_session_maker()
    queries = CredentialQueryRepository(session_factory=factory)
    runtime = ProviderToolCredentialRuntime(
        catalog=BuiltinToolManageService(queries, ToolOAuthClientRepository(factory)),
        controller=controller,
        provider_id=provider_id,
        console_api_url=dify_config.CONSOLE_API_URL,
    )
    service = ToolCredentialService(
        credentials=queries,
        runtime=runtime,
        refresh_lock=RedisCredentialRefreshLock(client=redis_client),
        providers=runtime.provider_names,
    )
    return runtime.resolve(service=service, workspace_id=workspace_id, credential_id=credential_id)


@dataclass(frozen=True, slots=True)
class BuiltinTools:
    catalog: "BuiltinToolManageService"
    credentials: BuiltinToolCredentials
    oauth: ToolOAuthService


def build_builtin_tools(
    *, database_client: sessionmaker[Session], queries: CredentialQueryRepository, redis: RedisClientWrapper
) -> BuiltinTools:
    """Bind provider I/O, the shared visibility reader and a workspace-scoped creation lock."""
    from services.tools.builtin_tools_manage_service import BuiltinToolManageService

    catalog = BuiltinToolManageService(queries, ToolOAuthClientRepository(database_client))
    credentials = BuiltinToolCredentials(
        queries=queries,
        providers=catalog,
        writer=BuiltinCredentialRepository(database_client, lambda key: redis.lock(key, timeout=20)),
    )
    oauth = ToolOAuthService(
        clients=catalog,
        credentials=credentials,
        contexts=OAuthProxyService,
        transport=OAuthHandler,
        console_api_url=dify_config.CONSOLE_API_URL,
        context_max_age=OAuthProxyService.__MAX_AGE__,
    )
    return BuiltinTools(catalog=catalog, credentials=credentials, oauth=oauth)


def build_api_tools(database_client: sessionmaker[Session], request_env: str | None = None) -> "ApiToolManageService":
    """Bind schema environment explicitly. Migration callers have no HTTP headers."""
    return _api_tool_factory(database_client)(request_env)


def _api_tool_factory(database_client: sessionmaker[Session]) -> Callable[[str | None], "ApiToolManageService"]:
    """Bind one detached reader while keeping schema selection local to each runtime."""
    from adapters.tools.api_runtime import ApiToolRuntime
    from repositories.tools.api_tool_providers import ApiToolProviderRepository
    from services.tools.api_tools_manage_service import ApiToolManageService

    providers = ApiToolProviderRepository(database_client)

    def bind(request_env: str | None) -> ApiToolManageService:
        return ApiToolManageService(providers, ApiToolRuntime(database_client, request_env))

    return bind


def build_workflow_tools(database_client: sessionmaker[Session]) -> "WorkflowToolManageService":
    """Share workflow management across Console, OpenAPI, imports and the mixed provider catalog."""
    from adapters.tools.workflow_runtime import WorkflowToolRuntime
    from repositories.tools.workflow_providers import WorkflowToolRepository
    from services.tools.workflow_tools_manage_service import WorkflowToolManageService

    return WorkflowToolManageService(WorkflowToolRepository(database_client), WorkflowToolRuntime())


@dataclass(frozen=True, slots=True)
class ToolProviders:
    mcp: MCPProviders
    catalog: "ToolCommonService"
    workflow: "WorkflowToolManageService"
    api: Callable[[str | None], "ApiToolManageService"]


def build_tool_providers(database_client: sessionmaker[Session]) -> ToolProviders:
    """Share stateless catalog readers. Never retain a request-supplied environment in the application."""
    from services.tools.tools_manage_service import ToolCommonService

    workflow = build_workflow_tools(database_client)
    bind_api = _api_tool_factory(database_client)
    default_api = bind_api(None)

    def api(request_env: str | None) -> "ApiToolManageService":
        return default_api if request_env is None else bind_api(request_env)

    mcp = MCPProviders(database_client)
    return ToolProviders(
        mcp=mcp, catalog=ToolCommonService(default_api, workflow, mcp.catalog_entries), workflow=workflow, api=api
    )
