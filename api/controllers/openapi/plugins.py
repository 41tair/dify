"""Plugins in one workspace: find them on the marketplace, install, check the install, upgrade, remove."""

from __future__ import annotations

from collections.abc import Generator, Sequence
from contextlib import contextmanager
from http import HTTPStatus
from typing import Final

import httpx
from flask_restx import Resource
from werkzeug.exceptions import BadRequest

from constants.personal_access_token import PersonalAccessTokenPolicy
from controllers.common.rbac import RBACPermission
from controllers.openapi import openapi_ns
from controllers.openapi._contract import Example, Kind, endpoint, op_of
from controllers.openapi._errors import (
    MarketplaceUnavailable,
    PluginInstallForbidden,
    PluginNotInstalled,
    PluginServiceUnavailable,
)
from controllers.openapi._models import (
    Hint,
    PluginDeleteResponse,
    PluginInstallPayload,
    PluginTaskItem,
    PluginTaskResponse,
    PluginTaskStartResponse,
)
from controllers.openapi.auth.context import Context
from controllers.openapi.auth.requirements import (
    WORKSPACE_READ_GUARDS,
    CheckPluginInstallSetting,
    workspace_write_guards,
)
from controllers.openapi.model_providers import ModelProviderApi
from controllers.openapi.plugin_catalog import catalog_errors, provides_of, require_marketplace
from controllers.openapi.tool_providers import ToolProviderApi
from core.plugin.entities.plugin_daemon import PluginInstallTaskStatus
from core.plugin.impl.exc import PluginDaemonClientSideError, PluginDaemonInternalError
from core.plugin.plugin_service import PluginService
from extensions.ext_application_services import application_services
from machinery.context import RequestContext
from services.errors.plugin import PluginInstallationForbiddenError
from services.plugin.catalog_contracts import InstalledPlugin

_IN_FLIGHT: Final = frozenset({PluginInstallTaskStatus.Pending, PluginInstallTaskStatus.Running})

_TASK_READ: Final = (*WORKSPACE_READ_GUARDS, CheckPluginInstallSetting())


@contextmanager
def _plugin_errors() -> Generator[None]:
    try:
        yield
    except PluginInstallationForbiddenError as error:
        raise PluginInstallForbidden(str(error)) from error
    except PluginDaemonClientSideError as error:
        raise BadRequest(error.description) from error
    except PluginDaemonInternalError as error:
        raise PluginServiceUnavailable() from error
    except httpx.HTTPError as error:
        # The daemon client wraps its own transport errors, so a raw httpx error comes from the marketplace.
        raise MarketplaceUnavailable() from error


def _installed_by_id(context: RequestContext) -> dict[str, InstalledPlugin]:
    """Resolve current installation IDs and providers within the admitted workspace."""
    with catalog_errors():
        return application_services().plugin_catalog.installed_by_id(context)


def _installed(context: RequestContext, plugin_id: str) -> InstalledPlugin:
    """Return the workspace installation or the existing plugin-not-installed error."""
    plugin = _installed_by_id(context).get(plugin_id)
    if plugin is None:
        raise PluginNotInstalled(f"Plugin {plugin_id} is not installed.")
    return plugin


def _task_hint(workspace_id: str, task_id: str) -> Hint:
    return Hint(
        summary="Check again until success or failed",
        op=op_of(PluginTaskApi.get),
        input={"workspace_id": workspace_id, "task_id": task_id},
    )


def _start_response(
    context: RequestContext, task_id: str, all_installed: bool, plugin_ids: Sequence[str]
) -> PluginTaskStartResponse:
    hints = (
        _provider_hints(context, plugin_ids) if all_installed else [_task_hint(context.active_workspace_id, task_id)]
    )
    return PluginTaskStartResponse(task_id=task_id, all_installed=all_installed, hints=hints)


def _plugin_id_of(identifier: str) -> str:
    return identifier.split(":", 1)[0]


def _provider_hints(context: RequestContext, plugin_ids: Sequence[str]) -> list[Hint]:
    workspace_id = context.active_workspace_id
    installed = _installed_by_id(context)
    hints: list[Hint] = []
    for plugin_id in plugin_ids:
        plugin = installed.get(plugin_id)
        if plugin is None:
            continue
        provides = provides_of(plugin)
        if provides.model_provider:
            hints.append(
                Hint(
                    summary="Set a credential for the new model provider",
                    op=op_of(ModelProviderApi.get),
                    input={"workspace_id": workspace_id, "provider": provides.model_provider},
                )
            )
        if provides.tool_provider:
            hints.append(
                Hint(
                    summary="Set a credential for the new tools",
                    op=op_of(ToolProviderApi.get),
                    input={"workspace_id": workspace_id, "provider": provides.tool_provider},
                )
            )
    return hints


@openapi_ns.route("/workspaces/<string:workspace_id>/plugins:install")
class PluginInstallApi(Resource):
    @endpoint(
        op="install.plugin",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Start installing marketplace plugins; finishes in the background, check describe.plugin.task",
        examples=(Example(title="Install one plugin", input={"identifiers": ["langgenius/openai:0.2.1@<sha256>"]}),),
        requirements=workspace_write_guards(
            RBACPermission.PLUGIN_INSTALL, roles=None, extra=(CheckPluginInstallSetting(),)
        ),
        body=PluginInstallPayload,
        returns=(HTTPStatus.OK, PluginTaskStartResponse, "Install started"),
    )
    def post(self, ctx: Context, workspace_id: str, *, body: PluginInstallPayload):
        require_marketplace()
        with _plugin_errors():
            started = PluginService.install_from_marketplace_pkg(
                ctx.request_context.active_workspace_id, body.identifiers
            )
        plugin_ids = [_plugin_id_of(identifier) for identifier in body.identifiers]
        return _start_response(ctx.request_context, started.task_id, started.all_installed, plugin_ids)


@openapi_ns.route("/workspaces/<string:workspace_id>/plugin-tasks/<string:task_id>")
class PluginTaskApi(Resource):
    @endpoint(
        op="describe.plugin.task",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Progress of a plugin install or upgrade; check again while pending or running",
        examples=(Example(title="Check an install", input={"task_id": "<task_id>"}),),
        requirements=_TASK_READ,
        returns=(HTTPStatus.OK, PluginTaskResponse, "Install task"),
    )
    def get(self, ctx: Context, workspace_id: str, task_id: str):
        with _plugin_errors():
            task = PluginService.fetch_install_task(ctx.request_context.active_workspace_id, task_id)
        if task.status in _IN_FLIGHT:
            hints = [_task_hint(ctx.request_context.active_workspace_id, task_id)]
        elif task.status == PluginInstallTaskStatus.Success:
            hints = _provider_hints(ctx.request_context, [plugin.plugin_id for plugin in task.plugins])
        else:
            hints = []
        return PluginTaskResponse(
            task_id=task_id,
            status=task.status,
            plugins=[
                PluginTaskItem(
                    plugin_id=plugin.plugin_id,
                    identifier=plugin.plugin_unique_identifier,
                    status=plugin.status,
                    message=plugin.message,
                )
                for plugin in task.plugins
            ],
            hints=hints,
        )


@openapi_ns.route("/workspaces/<string:workspace_id>/plugins/<path:plugin_id>")
class PluginApi(Resource):
    @endpoint(
        op="delete.plugin",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Uninstall a plugin from the workspace",
        examples=(Example(title="Uninstall OpenAI", input={"plugin_id": "langgenius/openai"}),),
        requirements=workspace_write_guards(
            RBACPermission.PLUGIN_DELETE, roles=None, extra=(CheckPluginInstallSetting(),)
        ),
        returns=(HTTPStatus.OK, PluginDeleteResponse, "Plugin uninstalled"),
    )
    def delete(self, ctx: Context, workspace_id: str, plugin_id: str):
        plugin = _installed(ctx.request_context, plugin_id)
        with _plugin_errors():
            uninstalled = PluginService.uninstall(ctx.request_context.active_workspace_id, plugin.installation_id)
        if not uninstalled:
            raise PluginServiceUnavailable()
        return PluginDeleteResponse(plugin_id=plugin_id, deleted=True)
