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
from controllers.openapi.auth.requirements import (
    WORKSPACE_READ_GUARDS,
    CheckPluginInstallSetting,
    workspace_write_guards,
)
from controllers.openapi.model_providers import ModelProviderApi
from controllers.openapi.plugin_catalog import catalog_errors, provides_of, require_marketplace
from controllers.openapi.tool_providers import ToolProviderApi
from core.plugin.impl.exc import PluginDaemonClientSideError, PluginDaemonInternalError
from extensions.ext_application_services import application_services
from machinery.context import RequestContext
from services.errors.plugin import PluginInstallationForbiddenError
from services.plugin.catalog_contracts import InstalledPlugin
from services.plugin.lifecycle import PluginNotInstalledError, PluginUninstallError

_TASK_READ: Final = (*WORKSPACE_READ_GUARDS, CheckPluginInstallSetting())


@contextmanager
def _plugin_errors() -> Generator[None]:
    try:
        yield
    except PluginNotInstalledError as error:
        raise PluginNotInstalled(str(error)) from error
    except PluginUninstallError as error:
        raise PluginServiceUnavailable() from error
    except PluginInstallationForbiddenError as error:
        raise PluginInstallForbidden(str(error)) from error
    except PluginDaemonClientSideError as error:
        raise BadRequest(error.description) from error
    except PluginDaemonInternalError as error:
        raise PluginServiceUnavailable() from error
    except httpx.HTTPError as error:
        # The daemon client wraps its own transport errors, so a raw httpx error comes from the marketplace.
        raise MarketplaceUnavailable() from error


def _task_hint(workspace_id: str, task_id: str) -> Hint:
    return Hint(
        summary="Check again until success or failed",
        op=op_of(PluginTaskApi.get),
        input={"workspace_id": workspace_id, "task_id": task_id},
    )


def _provider_hints(context: RequestContext, providers: Sequence[InstalledPlugin]) -> list[Hint]:
    workspace_id = context.active_workspace_id
    hints: list[Hint] = []
    for plugin in providers:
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
        context="workspace",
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
    def post(self, ctx: RequestContext, workspace_id: str, *, body: PluginInstallPayload):
        require_marketplace()
        with catalog_errors(), _plugin_errors():
            started, providers = application_services().plugins.lifecycle.start_install(ctx, body.identifiers)
        hints = (
            _provider_hints(ctx, providers)
            if started.all_installed
            else [_task_hint(ctx.active_workspace_id, started.task_id)]
        )
        return PluginTaskStartResponse(task_id=started.task_id, all_installed=started.all_installed, hints=hints)


@openapi_ns.route("/workspaces/<string:workspace_id>/plugin-tasks/<string:task_id>")
class PluginTaskApi(Resource):
    @endpoint(
        context="workspace",
        op="describe.plugin.task",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Progress of a plugin install or upgrade; check again while pending or running",
        examples=(Example(title="Check an install", input={"task_id": "<task_id>"}),),
        requirements=_TASK_READ,
        returns=(HTTPStatus.OK, PluginTaskResponse, "Install task"),
    )
    def get(self, ctx: RequestContext, workspace_id: str, task_id: str):
        with catalog_errors(), _plugin_errors():
            progress = application_services().plugins.lifecycle.progress(ctx, task_id)
        task = progress.task
        hints = (
            [_task_hint(ctx.active_workspace_id, task_id)]
            if progress.poll
            else _provider_hints(ctx, progress.providers)
        )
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
        context="workspace",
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
    def delete(self, ctx: RequestContext, workspace_id: str, plugin_id: str):
        with catalog_errors(), _plugin_errors():
            application_services().plugins.lifecycle.uninstall_by_id(ctx, plugin_id)
        return PluginDeleteResponse(plugin_id=plugin_id, deleted=True)
