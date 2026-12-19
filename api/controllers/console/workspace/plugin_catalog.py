"""Workspace plugin discovery, public icons and permission-gated package previews."""

import io

from flask import request, send_file
from flask_restx import Resource

from configs import dify_config
from controllers.common.errors import InvalidArgumentError
from controllers.common.fields import BinaryFileResponse
from controllers.common.rbac import RBACPermission
from controllers.common.schema import query_params_from_model, register_response_schema_models, register_schema_models
from controllers.console import console_ns
from controllers.console.flask_admission import console_account_admission
from controllers.console.workspace.error import PluginOperationError
from controllers.console.workspace.plugin_permission import plugin_admission
from controllers.console.wraps import model_validate, setup_required
from domain.plugins.catalog import PluginCategory
from domain.plugins.permissions import PluginAction
from extensions.ext_application_services import application_services
from fields.plugin_catalog import (
    ParserAsset,
    ParserIcon,
    ParserLatest,
    ParserList,
    ParserPluginIdentifierQuery,
    ParserReadme,
    PluginCategoryBuiltinToolProviderResponse,
    PluginCategoryBuiltinToolResponse,
    PluginCategoryInstalledPluginResponse,
    PluginCategoryListQuery,
    PluginCategoryListResponse,
    PluginInstallationsResponse,
    PluginInstalledIdsQuery,
    PluginInstalledIdsResponse,
    PluginListResponse,
    PluginManifestResponse,
    PluginReadmeResponse,
    PluginVersionsResponse,
)
from graphon.model_runtime.utils.encoders import jsonable_encoder
from libs.external_api import error_responses
from libs.flask_restx_compat import BINARY_RESPONSE_MEDIA_TYPES_VENDOR_KEY
from libs.helper import dump_response
from machinery.context import RequestContext
from services.plugin.catalog_contracts import CatalogRequestError

register_schema_models(
    console_ns,
    ParserList,
    PluginCategoryListQuery,
    PluginInstalledIdsQuery,
    ParserLatest,
    ParserIcon,
    ParserAsset,
    ParserPluginIdentifierQuery,
    ParserReadme,
)
register_response_schema_models(
    console_ns,
    BinaryFileResponse,
    PluginCategoryInstalledPluginResponse,
    PluginCategoryBuiltinToolResponse,
    PluginCategoryBuiltinToolProviderResponse,
    PluginCategoryListResponse,
    PluginListResponse,
    PluginInstalledIdsResponse,
    PluginVersionsResponse,
    PluginInstallationsResponse,
    PluginManifestResponse,
    PluginReadmeResponse,
)


@console_ns.route("/workspaces/current/plugin/list")
class PluginListApi(Resource):
    @error_responses(PluginOperationError)
    @console_ns.doc(params=query_params_from_model(ParserList))
    @console_ns.response(200, "Success", console_ns.models[PluginListResponse.__name__])
    @console_account_admission()
    @model_validate(ParserList)
    def get(self, req_data: ParserList, context: RequestContext):
        try:
            plugins_with_total = application_services().plugin_catalog.list_with_total(
                context, req_data.page, req_data.page_size
            )
        except CatalogRequestError as e:
            raise PluginOperationError(str(e)) from e

        return jsonable_encoder({"plugins": plugins_with_total.plugins, "total": plugins_with_total.total})


@console_ns.route("/workspaces/current/plugin/<string:category>/list")
class PluginCategoryListApi(Resource):
    @error_responses(PluginOperationError)
    @console_ns.doc(params=query_params_from_model(PluginCategoryListQuery))
    @console_ns.response(200, "Success", console_ns.models[PluginCategoryListResponse.__name__])
    @console_account_admission()
    def get(self, context: RequestContext, category: str):
        args = PluginCategoryListQuery.model_validate(
            {**request.args.to_dict(flat=True), "tags": request.args.getlist("tags")}
        )

        try:
            plugin_category = PluginCategory(category)
        except ValueError as caught_error:
            raise InvalidArgumentError("invalid plugin category") from caught_error

        try:
            plugins = application_services().plugin_catalog.list_by_category(
                context,
                plugin_category,
                args.page,
                args.page_size,
                query=args.query,
                tags=args.tags,
                language=args.language,
            )
        except CatalogRequestError as e:
            raise PluginOperationError(str(e)) from e

        return dump_response(
            PluginCategoryListResponse,
            {
                "plugins": jsonable_encoder(plugins.plugins),
                "builtin_tools": plugins.builtin_tools,
                "has_more": plugins.has_more,
            },
        )


@console_ns.route("/workspaces/current/plugin/installed-ids")
class PluginInstalledIdsApi(Resource):
    @error_responses(PluginOperationError)
    @console_ns.doc(params=query_params_from_model(PluginInstalledIdsQuery))
    @console_ns.response(200, "Success", console_ns.models[PluginInstalledIdsResponse.__name__])
    @console_account_admission()
    @model_validate(PluginInstalledIdsQuery)
    def get(self, req_data: PluginInstalledIdsQuery, context: RequestContext):
        try:
            plugin_ids = application_services().plugin_catalog.list_installed_plugin_ids(context, req_data.category)
        except CatalogRequestError as e:
            raise PluginOperationError(str(e)) from e

        return dump_response(PluginInstalledIdsResponse, {"plugin_ids": plugin_ids})


@console_ns.route("/workspaces/current/plugin/list/latest-versions")
class PluginListLatestVersionsApi(Resource):
    @error_responses(PluginOperationError)
    @console_ns.expect(console_ns.models[ParserLatest.__name__])
    @console_ns.response(200, "Success", console_ns.models[PluginVersionsResponse.__name__])
    @console_account_admission()
    @model_validate(ParserLatest)
    def post(self, req_data: ParserLatest, context: RequestContext):
        try:
            versions = application_services().plugin_catalog.list_latest_versions(req_data.plugin_ids)
        except CatalogRequestError as e:
            raise PluginOperationError(str(e)) from e

        return jsonable_encoder({"versions": versions})


@console_ns.route("/workspaces/current/plugin/list/installations/ids")
class PluginListInstallationsFromIdsApi(Resource):
    @error_responses(PluginOperationError)
    @console_ns.expect(console_ns.models[ParserLatest.__name__])
    @console_ns.response(200, "Success", console_ns.models[PluginInstallationsResponse.__name__])
    @console_account_admission()
    @model_validate(ParserLatest)
    def post(self, req_data: ParserLatest, context: RequestContext):
        try:
            plugins = application_services().plugin_catalog.list_installations_from_ids(context, req_data.plugin_ids)
        except CatalogRequestError as e:
            raise PluginOperationError(str(e)) from e

        return jsonable_encoder({"plugins": plugins})


@console_ns.route("/workspaces/current/plugin/icon")
class PluginIconApi(Resource):
    @error_responses(PluginOperationError)
    @console_ns.doc(params=query_params_from_model(ParserIcon))
    @console_ns.doc(
        produces=["*/*"],
        vendor={BINARY_RESPONSE_MEDIA_TYPES_VENDOR_KEY: ["*/*"]},
    )
    @console_ns.response(200, "Success", console_ns.models[BinaryFileResponse.__name__])
    @setup_required
    @model_validate(ParserIcon)
    def get(self, req_data: ParserIcon):
        try:
            icon_bytes, mimetype = application_services().plugin_catalog.content.get_asset(
                req_data.tenant_id, req_data.filename
            )
        except CatalogRequestError as e:
            raise PluginOperationError(str(e)) from e

        icon_cache_max_age = dify_config.TOOL_ICON_CACHE_MAX_AGE
        return send_file(io.BytesIO(icon_bytes), mimetype=mimetype, max_age=icon_cache_max_age)


@console_ns.route("/workspaces/current/plugin/asset")
class PluginAssetApi(Resource):
    @error_responses(PluginOperationError)
    @console_ns.doc(params=query_params_from_model(ParserAsset))
    @console_ns.doc(
        produces=["application/octet-stream"],
        vendor={BINARY_RESPONSE_MEDIA_TYPES_VENDOR_KEY: ["application/octet-stream"]},
    )
    @console_ns.response(200, "Success", console_ns.models[BinaryFileResponse.__name__])
    @console_account_admission()
    @model_validate(ParserAsset)
    def get(self, req_data: ParserAsset, context: RequestContext):
        try:
            binary = application_services().plugin_catalog.extract_asset(
                context, req_data.plugin_unique_identifier, req_data.file_name
            )
            return send_file(io.BytesIO(binary), mimetype="application/octet-stream")
        except CatalogRequestError as e:
            raise PluginOperationError(str(e)) from e


@console_ns.route("/workspaces/current/plugin/marketplace/pkg")
class PluginFetchMarketplacePkgApi(Resource):
    @error_responses(PluginOperationError)
    @console_ns.doc(params=query_params_from_model(ParserPluginIdentifierQuery))
    @console_ns.response(200, "Success", console_ns.models[PluginManifestResponse.__name__])
    @plugin_admission(PluginAction.INSTALL, rbac=RBACPermission.PLUGIN_INSTALL)
    @model_validate(ParserPluginIdentifierQuery)
    def get(self, req_data: ParserPluginIdentifierQuery, context: RequestContext):
        try:
            return jsonable_encoder(
                {
                    "manifest": application_services().plugin_catalog.fetch_marketplace_pkg(
                        context.active_workspace_id,
                        req_data.plugin_unique_identifier,
                    )
                }
            )
        except CatalogRequestError as e:
            raise PluginOperationError(str(e)) from e


@console_ns.route("/workspaces/current/plugin/fetch-manifest")
class PluginFetchManifestApi(Resource):
    @error_responses(PluginOperationError)
    @console_ns.doc(params=query_params_from_model(ParserPluginIdentifierQuery))
    @console_ns.response(200, "Success", console_ns.models[PluginManifestResponse.__name__])
    @plugin_admission(PluginAction.INSTALL, rbac=RBACPermission.PLUGIN_INSTALL)
    @model_validate(ParserPluginIdentifierQuery)
    def get(self, req_data: ParserPluginIdentifierQuery, context: RequestContext):
        try:
            return jsonable_encoder(
                {
                    "manifest": application_services().plugin_catalog.content.manifest(
                        context.active_workspace_id, req_data.plugin_unique_identifier
                    )
                },
            )
        except CatalogRequestError as e:
            raise PluginOperationError(str(e)) from e


@console_ns.route("/workspaces/current/plugin/readme")
class PluginReadmeApi(Resource):
    @console_ns.doc(params=query_params_from_model(ParserReadme))
    @console_ns.response(200, "Success", console_ns.models[PluginReadmeResponse.__name__])
    @console_account_admission()
    @model_validate(ParserReadme)
    def get(self, req_data: ParserReadme, context: RequestContext):
        return jsonable_encoder(
            {
                "readme": application_services().plugin_catalog.readme(
                    context, req_data.plugin_unique_identifier, req_data.language
                )
            },
        )
