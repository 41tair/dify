"""Workspace workflow tool routes. Write guards keep the original role, RBAC and initialization order."""

from collections.abc import Mapping

from flask_restx import Resource
from pydantic import BaseModel, Field, field_validator, model_validator
from werkzeug.exceptions import BadRequest

from controllers.common.fields import SimpleResultResponse
from controllers.common.rbac import RBACCheck, Workspace
from controllers.common.schema import (
    query_params_from_model,
    query_params_from_request,
    register_response_schema_models,
    register_schema_models,
)
from controllers.console import console_ns
from controllers.console.flask_admission import console_account_admission
from controllers.console.workspace.tool_providers import (
    ToolApiListResponse,
    ToolEmojiIcon,
    ToolProviderListResponse,
    _dump_tool_provider_payload_list,
)
from controllers.console.wraps import (
    RBACPermission,
    account_initialization_required,
    is_admin_or_owner_required,
    model_validate,
    rbac_permission_required,
    setup_required,
    with_current_tenant_id,
    with_current_user_id,
)
from core.tools.entities.api_entities import ToolApiEntity
from extensions.ext_application_services import application_services
from fields.base import ResponseModel
from libs.helper import alphanumeric, dump_response, uuid_value
from libs.login import login_required
from machinery.context import RequestContext
from services.tools.workflow_contracts import (
    ExistingWorkflowTool,
    NewWorkflowTool,
    WorkflowToolParameterConfiguration,
    WorkflowToolSettings,
)
from services.workflow.tool_credentials import WorkflowToolEndUserAuthError


class WorkflowToolBasePayload(BaseModel):
    name: str
    label: str
    description: str
    icon: ToolEmojiIcon
    parameters: list[WorkflowToolParameterConfiguration] = Field(default_factory=list)
    privacy_policy: str | None = ""
    labels: list[str] | None = None

    def settings(self) -> WorkflowToolSettings:
        """Translate editor defaults into a complete replacement including cleared labels."""
        return WorkflowToolSettings(
            self.name,
            self.label,
            self.icon.model_dump(mode="json"),
            self.description,
            self.parameters,
            self.privacy_policy or "",
            self.labels or [],
        )

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return alphanumeric(value)


class WorkflowToolCreatePayload(WorkflowToolBasePayload):
    workflow_app_id: str

    @field_validator("workflow_app_id")
    @classmethod
    def validate_workflow_app_id(cls, value: str) -> str:
        return uuid_value(value)


class WorkflowToolUpdatePayload(WorkflowToolBasePayload):
    workflow_tool_id: str

    @field_validator("workflow_tool_id")
    @classmethod
    def validate_workflow_tool_id(cls, value: str) -> str:
        return uuid_value(value)


class WorkflowToolDeletePayload(BaseModel):
    workflow_tool_id: str

    @field_validator("workflow_tool_id")
    @classmethod
    def validate_workflow_tool_id(cls, value: str) -> str:
        return uuid_value(value)


class WorkflowToolGetQuery(BaseModel):
    workflow_tool_id: str | None = None
    workflow_app_id: str | None = None

    @field_validator("workflow_tool_id", "workflow_app_id")
    @classmethod
    def validate_ids(cls, value: str | None) -> str | None:
        if value is None:
            return value
        return uuid_value(value)

    @model_validator(mode="after")
    def ensure_one(self) -> "WorkflowToolGetQuery":
        if not self.workflow_tool_id and not self.workflow_app_id:
            raise ValueError("workflow_tool_id or workflow_app_id is required")
        return self


class WorkflowToolListQuery(BaseModel):
    workflow_tool_id: str

    @field_validator("workflow_tool_id")
    @classmethod
    def validate_workflow_tool_id(cls, value: str) -> str:
        return uuid_value(value)


class WorkflowToolDetailResponse(ResponseModel):
    name: str
    label: str
    workflow_tool_id: str
    workflow_app_id: str
    icon: ToolEmojiIcon
    description: str
    parameters: list[WorkflowToolParameterConfiguration]
    output_schema: Mapping[str, object] = Field(default_factory=dict)
    tool: ToolApiEntity
    synced: bool
    privacy_policy: str | None = None


register_schema_models(
    console_ns,
    WorkflowToolGetQuery,
    WorkflowToolListQuery,
    WorkflowToolCreatePayload,
    WorkflowToolUpdatePayload,
    WorkflowToolDeletePayload,
)
register_response_schema_models(console_ns, WorkflowToolDetailResponse)


@console_ns.route("/workspaces/current/tool-provider/workflow/create")
class ToolWorkflowProviderCreateApi(Resource):
    @console_ns.expect(console_ns.models[WorkflowToolCreatePayload.__name__])
    @console_ns.response(200, "Workflow tool created successfully", console_ns.models[SimpleResultResponse.__name__])
    @setup_required
    @login_required
    @is_admin_or_owner_required
    @rbac_permission_required(RBACCheck(RBACPermission.TOOL_MANAGE, Workspace()))
    @account_initialization_required
    @with_current_user_id
    @with_current_tenant_id
    @model_validate(WorkflowToolCreatePayload)
    def post(self, req_data: WorkflowToolCreatePayload, tenant_id: str, user_id: str):
        """Pin the admitted publication or reject personal credentials without saving changes."""
        try:
            application_services().workflow_tools.save(
                tenant_id, NewWorkflowTool(req_data.workflow_app_id, user_id), req_data.settings()
            )
        except WorkflowToolEndUserAuthError as exc:
            raise BadRequest(str(exc)) from exc
        return {"result": "success"}


@console_ns.route("/workspaces/current/tool-provider/workflow/update")
class ToolWorkflowProviderUpdateApi(Resource):
    @console_ns.expect(console_ns.models[WorkflowToolUpdatePayload.__name__])
    @console_ns.response(200, "Workflow tool updated successfully", console_ns.models[SimpleResultResponse.__name__])
    @setup_required
    @login_required
    @is_admin_or_owner_required
    @rbac_permission_required(RBACCheck(RBACPermission.TOOL_MANAGE, Workspace()))
    @account_initialization_required
    @with_current_tenant_id
    @model_validate(WorkflowToolUpdatePayload)
    def post(self, req_data: WorkflowToolUpdatePayload, tenant_id: str):
        """Pin the admitted publication or reject personal credentials without saving changes."""
        try:
            application_services().workflow_tools.save(
                tenant_id, ExistingWorkflowTool(req_data.workflow_tool_id), req_data.settings()
            )
        except WorkflowToolEndUserAuthError as exc:
            raise BadRequest(str(exc)) from exc
        return {"result": "success"}


@console_ns.route("/workspaces/current/tool-provider/workflow/delete")
class ToolWorkflowProviderDeleteApi(Resource):
    @console_ns.expect(console_ns.models[WorkflowToolDeletePayload.__name__])
    @console_ns.response(200, "Workflow tool deleted successfully", console_ns.models[SimpleResultResponse.__name__])
    @setup_required
    @login_required
    @is_admin_or_owner_required
    @rbac_permission_required(RBACCheck(RBACPermission.TOOL_MANAGE, Workspace()))
    @account_initialization_required
    @with_current_tenant_id
    @model_validate(WorkflowToolDeletePayload)
    def post(self, req_data: WorkflowToolDeletePayload, tenant_id: str):
        """Remove the workspace tool if present. Repeated deletes succeed."""
        application_services().workflow_tools.delete(tenant_id, req_data.workflow_tool_id, require_available=False)
        return {"result": "success"}


@console_ns.route("/workspaces/current/tool-provider/workflow/get")
class ToolWorkflowProviderGetApi(Resource):
    @console_ns.doc(params=query_params_from_model(WorkflowToolGetQuery))
    @console_ns.response(
        200, "Workflow tool retrieved successfully", console_ns.models[WorkflowToolDetailResponse.__name__]
    )
    @console_account_admission()
    def get(self, context: RequestContext):
        """Resolve by tool or app within the active workspace and expose synchronization status."""
        query = query_params_from_request(WorkflowToolGetQuery)
        tool = application_services().workflow_tools.describe(
            context.active_workspace_id, tool_id=query.workflow_tool_id, app_id=query.workflow_app_id
        )
        return dump_response(WorkflowToolDetailResponse, tool)


@console_ns.route("/workspaces/current/tool-provider/workflow/tools")
class ToolWorkflowProviderListToolApi(Resource):
    @console_ns.doc(params=query_params_from_model(WorkflowToolListQuery))
    @console_ns.response(
        200, "Workflow provider tools retrieved successfully", console_ns.models[ToolApiListResponse.__name__]
    )
    @console_account_admission()
    def get(self, context: RequestContext):
        """Return the provider's pinned tool schema."""
        query = query_params_from_request(WorkflowToolListQuery)
        return dump_response(
            ToolApiListResponse,
            application_services().workflow_tools.list_tools(context.active_workspace_id, query.workflow_tool_id),
        )


@console_ns.route("/workspaces/current/tools/workflow")
class ToolWorkflowListApi(Resource):
    @console_ns.response(
        200, "Workflow tools retrieved successfully", console_ns.models[ToolProviderListResponse.__name__]
    )
    @console_account_admission()
    def get(self, context: RequestContext):
        """Return all usable workflow providers with their expanded tool schemas."""
        providers = application_services().workflow_tools.catalog_entries(
            context.active_workspace_id, include_tool=True
        )
        return _dump_tool_provider_payload_list(provider.to_dict() for provider in providers)
