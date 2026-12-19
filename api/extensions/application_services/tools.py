"""Compose built-in tool management and workflow credential resolution."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy.orm import Session, sessionmaker

from configs import dify_config
from core.db.session_factory import get_session_maker
from core.plugin.entities.plugin_daemon import CredentialType
from core.tools.builtin_tool.provider import BuiltinToolProviderController
from core.tools.plugin_tool.provider import PluginToolProviderController
from extensions.ext_redis import RedisClientWrapper, redis_client
from models.provider_ids import ToolProviderID
from repositories.credentials.builtin_tools import BuiltinCredentialRepository
from repositories.credentials.query_repository import CredentialQueryRepository
from services.credentials.redis_refresh_lock import RedisCredentialRefreshLock
from services.credentials.tool_runtime import ToolCredentialService
from services.credentials.tool_runtime_adapters import ProviderToolCredentialRuntime
from services.tools.builtin_credentials import BuiltinToolCredentials

if TYPE_CHECKING:
    from services.tools.builtin_tools_manage_service import BuiltinToolManageService


def resolve_tool_credentials(
    *, controller: BuiltinToolProviderController, provider_id: str, workspace_id: str, credential_id: str | None
) -> tuple[Mapping[str, object], CredentialType, str]:
    if isinstance(controller, PluginToolProviderController):
        provider = ToolProviderID(provider_id)
        providers = (
            (str(provider), provider.provider_name)
            if str(ToolProviderID(provider.provider_name)) == str(provider)
            else (str(provider),)
        )
    else:
        providers = (provider_id,)
    runtime = ProviderToolCredentialRuntime(
        controller=controller, provider_id=provider_id, console_api_url=dify_config.CONSOLE_API_URL
    )
    service = ToolCredentialService(
        credentials=CredentialQueryRepository(session_factory=get_session_maker()),
        runtime=runtime,
        refresh_lock=RedisCredentialRefreshLock(client=redis_client),
        providers=providers,
    )
    return runtime.resolve(service=service, workspace_id=workspace_id, credential_id=credential_id)


@dataclass(frozen=True, slots=True)
class BuiltinTools:
    catalog: "BuiltinToolManageService"
    credentials: BuiltinToolCredentials


def build_builtin_tools(
    *, database_client: sessionmaker[Session], queries: CredentialQueryRepository, redis: RedisClientWrapper
) -> BuiltinTools:
    """Bind provider I/O, the shared visibility reader and a workspace-scoped creation lock."""
    from services.tools.builtin_tools_manage_service import BuiltinToolManageService

    catalog = BuiltinToolManageService(queries)
    credentials = BuiltinToolCredentials(
        queries=queries,
        providers=catalog,
        writer=BuiltinCredentialRepository(database_client, lambda key: redis.lock(key, timeout=20)),
    )
    return BuiltinTools(catalog=catalog, credentials=credentials)
