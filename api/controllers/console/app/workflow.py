import json
import logging
from typing import Any

from flask_restx import Resource
from pydantic import (
    RootModel,
)

from controllers.common.controller_schemas import DefaultBlockConfigQuery
from controllers.common.rbac import PlainApp, RBACCheck
from controllers.common.schema import (
    query_params_from_model,
    register_response_schema_models,
    register_schema_models,
)
from controllers.console import console_ns
from controllers.console.app.admission import console_app_admission
from controllers.console.flask_admission import console_account_admission
from controllers.console.wraps import (
    RBACPermission,
    edit_permission_required,
    model_validate,
    rbac_permission_required,
)
from extensions.ext_application_services import application_services
from fields.base import ResponseModel
from machinery.context import AppRequestContext, RequestContext
from models.model import AppMode

logger = logging.getLogger(__name__)


class DefaultBlockConfigItemResponse(ResponseModel):
    type: str
    config: dict[str, Any]


class DefaultBlockConfigsResponse(RootModel[list[DefaultBlockConfigItemResponse]]):
    pass


class DefaultBlockConfigResponse(RootModel[dict[str, Any]]):
    root: dict[str, Any]


register_schema_models(console_ns, DefaultBlockConfigQuery)
register_response_schema_models(
    console_ns, DefaultBlockConfigItemResponse, DefaultBlockConfigsResponse, DefaultBlockConfigResponse
)


@console_ns.route("/apps/<uuid:app_id>/workflows/default-workflow-block-configs")
class DefaultBlockConfigsApi(Resource):
    @console_ns.doc("get_default_block_configs")
    @console_ns.doc(description="Get default block configurations for workflow")
    @console_ns.doc(params={"app_id": "Application ID"})
    @console_ns.response(
        200,
        "Default block configurations retrieved successfully",
        console_ns.models[DefaultBlockConfigsResponse.__name__],
    )
    @console_account_admission()
    @edit_permission_required
    @rbac_permission_required(RBACCheck(RBACPermission.APP_VIEW_LAYOUT, PlainApp()))
    @console_app_admission(modes=(AppMode.ADVANCED_CHAT, AppMode.WORKFLOW))
    def get(self, context: RequestContext, app: AppRequestContext):
        """
        Get default block config
        """
        return application_services().workflow_debug.blocks.get_default_block_configs()


@console_ns.route("/apps/<uuid:app_id>/workflows/default-workflow-block-configs/<string:block_type>")
class DefaultBlockConfigApi(Resource):
    @console_ns.doc("get_default_block_config")
    @console_ns.doc(description="Get default block configuration by type")
    @console_ns.doc(params={"app_id": "Application ID", "block_type": "Block type"})
    @console_ns.response(
        200,
        "Default block configuration retrieved successfully",
        console_ns.models[DefaultBlockConfigResponse.__name__],
    )
    @console_ns.response(404, "Block type not found")
    @console_ns.doc(params=query_params_from_model(DefaultBlockConfigQuery))
    @console_account_admission()
    @edit_permission_required
    @rbac_permission_required(RBACCheck(RBACPermission.APP_VIEW_LAYOUT, PlainApp()))
    @console_app_admission(modes=(AppMode.ADVANCED_CHAT, AppMode.WORKFLOW))
    @model_validate(DefaultBlockConfigQuery)
    def get(self, args: DefaultBlockConfigQuery, context: RequestContext, app: AppRequestContext, block_type: str):
        """
        Get default block config
        """

        filters = None
        if args.q:
            try:
                filters = json.loads(args.q)
            except json.JSONDecodeError as caught_error:
                raise ValueError("Invalid filters") from caught_error

        return application_services().workflow_debug.blocks.get_default_block_config(
            node_type=block_type, filters=filters
        )
