"""OpenAPI plugin catalog reads. Authentication owns workspace and caller resolution."""

from collections.abc import Generator
from contextlib import contextmanager
from http import HTTPStatus

import httpx
from flask_restx import Resource
from werkzeug.exceptions import BadRequest

from configs import dify_config
from constants.personal_access_token import PersonalAccessTokenPolicy
from controllers.openapi import openapi_ns
from controllers.openapi._contract import Example, Kind, endpoint
from controllers.openapi._errors import MarketplaceDisabled, MarketplaceUnavailable, PluginServiceUnavailable
from controllers.openapi._i18n import localized
from controllers.openapi._models import (
    MarketplacePluginListResponse,
    MarketplacePluginQuery,
    MarketplacePluginRow,
    PluginListQuery,
    PluginListResponse,
    PluginProvides,
    PluginRow,
)
from controllers.openapi.auth.requirements import WORKSPACE_READ_GUARDS
from extensions.ext_application_services import application_services
from machinery.context import RequestContext
from services.plugin.catalog_contracts import (
    CatalogRequestError,
    CatalogUnavailableError,
    InstalledPlugin,
    MarketplaceSearchUnavailableError,
)


def require_marketplace() -> None:
    """Reject disabled marketplace reads and installs before contacting external services."""
    if not dify_config.MARKETPLACE_ENABLED:
        raise MarketplaceDisabled()


@contextmanager
def catalog_errors() -> Generator[None]:
    """Map failed reads to the established OpenAPI client, daemon and marketplace errors."""
    try:
        yield
    except CatalogRequestError as error:
        raise BadRequest(str(error)) from error
    except CatalogUnavailableError as error:
        raise PluginServiceUnavailable() from error
    except (MarketplaceSearchUnavailableError, httpx.HTTPError) as error:
        raise MarketplaceUnavailable() from error


def provides_of(plugin: InstalledPlugin) -> PluginProvides:
    """Render previously resolved provider IDs, including absent model or tool providers."""
    return PluginProvides(model_provider=plugin.model_provider, tool_provider=plugin.tool_provider)


@openapi_ns.route("/workspaces/<string:workspace_id>/marketplace/plugins")
class MarketplacePluginsApi(Resource):
    @endpoint(
        context="workspace",
        op="get.marketplace.plugin",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.LIST,
        summary="Search the marketplace for plugins to install; each hit says if it is installed here",
        examples=(
            Example(title="Find model plugins for OpenAI", input={"query": "openai", "category": "model"}),
            Example(title="Most installed tool plugins", input={"category": "tool"}),
        ),
        requirements=WORKSPACE_READ_GUARDS,
        query=MarketplacePluginQuery,
        returns=(HTTPStatus.OK, MarketplacePluginListResponse, "Marketplace plugins"),
    )
    def get(self, ctx: RequestContext, workspace_id: str, *, query: MarketplacePluginQuery):
        require_marketplace()
        with catalog_errors():
            page, installed = application_services().plugin_catalog.marketplace(
                ctx,
                query=query.query,
                category=query.category.value if query.category else "",
                page=query.page,
                page_size=query.limit,
            )
        language = ctx.interface_language
        rows = [
            MarketplacePluginRow(
                plugin_id=item.plugin_id,
                identifier=item.latest_package_identifier,
                version=item.latest_version,
                category=item.category,
                label=localized(item.label, language),
                brief=localized(item.brief, language),
                authorized_category=item.verification.authorized_category if item.verification else None,
                install_count=item.install_count,
                installed=item.plugin_id in installed,
                installed_version=installed[item.plugin_id].version if item.plugin_id in installed else None,
            )
            for item in page.plugins
        ]
        return MarketplacePluginListResponse.build(page=query.page, limit=query.limit, total=page.total, items=rows)


@openapi_ns.route("/workspaces/<string:workspace_id>/plugins")
class PluginsApi(Resource):
    @endpoint(
        context="workspace",
        op="get.plugin",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Plugins installed in the workspace, with the provider ids each one adds",
        examples=(Example(title="Installed model plugins", input={"category": "model"}),),
        requirements=WORKSPACE_READ_GUARDS,
        query=PluginListQuery,
        returns=(HTTPStatus.OK, PluginListResponse, "Installed plugins"),
    )
    def get(self, ctx: RequestContext, workspace_id: str, *, query: PluginListQuery):
        with catalog_errors():
            plugins = application_services().plugin_catalog.installed_versions(ctx, query.category)
        language = ctx.interface_language
        return PluginListResponse(
            data=[
                PluginRow(
                    plugin_id=plugin.plugin_id,
                    identifier=plugin.identifier,
                    version=plugin.version,
                    latest_version=latest,
                    category=plugin.category,
                    label=localized(plugin.label, language),
                    source=plugin.source,
                    provides=provides_of(plugin),
                )
                for plugin, latest in plugins
            ]
        )
