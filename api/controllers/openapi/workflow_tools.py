"""Workflow tools — workspace workflow apps published as tool providers."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from http import HTTPStatus
from typing import Final

from flask_restx import Resource
from werkzeug.exceptions import BadRequest

from constants.personal_access_token import PersonalAccessTokenPolicy
from controllers.common.fields import SimpleResultResponse
from controllers.common.rbac import RBACPermission
from controllers.openapi import openapi_ns
from controllers.openapi._contract import Effect, Example, Kind, endpoint
from controllers.openapi._errors import ProviderNotFound
from controllers.openapi._models import (
    WorkflowToolCreatePayload,
    WorkflowToolResponse,
    WorkflowToolSetPayload,
)
from controllers.openapi.auth.requirements import ADMIN_ROLES, WORKSPACE_READ_GUARDS, workspace_write_guards
from extensions.ext_application_services import application_services
from machinery.context import RequestContext
from services.tools.workflow_contracts import (
    ExistingWorkflowTool,
    NewWorkflowTool,
    WorkflowToolMissingError,
    WorkflowToolSettings,
)

_COLLECTION: Final = "/workspaces/<string:workspace_id>/workflow-tools"
_ITEM: Final = f"{_COLLECTION}/<string:workflow_tool_id>"

_MANAGE: Final = workspace_write_guards(RBACPermission.TOOL_MANAGE, roles=ADMIN_ROLES)


@contextmanager
def _workflow_tool_errors() -> Generator[None]:
    """Map a missing provider to 404 and validation failures to 400."""
    try:
        yield
    except WorkflowToolMissingError as error:
        raise ProviderNotFound("Tool not found") from error
    except ValueError as error:
        raise BadRequest(str(error)) from error


def _settings(body: WorkflowToolCreatePayload | WorkflowToolSetPayload) -> WorkflowToolSettings:
    """Translate a validated full replacement, clearing omitted labels and privacy policy."""
    return WorkflowToolSettings(
        body.name,
        body.label,
        body.icon.model_dump(mode="json"),
        body.description,
        body.parameters,
        body.privacy_policy or "",
        body.labels or [],
    )


@openapi_ns.route(_COLLECTION)
class WorkflowToolsApi(Resource):
    @endpoint(
        context="workspace",
        op="create.workflow_tool",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Publish a workflow app as a tool",
        examples=(
            Example(
                title="A summarizer tool",
                input={
                    "workflow_app_id": "<app_id>",
                    "name": "summarizer",
                    "label": "Summarizer",
                    "icon": {"background": "#252525", "content": "\U0001f4dd"},
                    "description": "Summarize a document",
                    "parameters": [],
                },
            ),
        ),
        requirements=_MANAGE,
        body=WorkflowToolCreatePayload,
        returns=(HTTPStatus.CREATED, WorkflowToolResponse, "Workflow tool created"),
    )
    def post(self, ctx: RequestContext, workspace_id: str, *, body: WorkflowToolCreatePayload):
        """Publish a workflow app as a tool.

        `workflow_app_id` names a workflow app whose published workflow backs
        the tool. Answers 400 for a duplicate name or app id, an unknown app,
        or an app without a published workflow.
        """
        with _workflow_tool_errors():
            tool = application_services().workflow_tools.publish(
                ctx.active_workspace_id, NewWorkflowTool(body.workflow_app_id, ctx.account_id), _settings(body)
            )
        return WorkflowToolResponse.model_validate(tool), HTTPStatus.CREATED


@openapi_ns.route(_ITEM)
class WorkflowToolApi(Resource):
    @endpoint(
        context="workspace",
        op="describe.workflow_tool",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="One workflow tool",
        examples=(Example(title="The summarizer tool", input={"workflow_tool_id": "<workflow_tool_id>"}),),
        requirements=WORKSPACE_READ_GUARDS,
        returns=(HTTPStatus.OK, WorkflowToolResponse, "Workflow tool"),
    )
    def get(self, ctx: RequestContext, workspace_id: str, workflow_tool_id: str):
        """Read one workflow tool.

        `synced` is false once the app's published workflow moved past the
        version this tool captured. Answers 404 when `workflow_tool_id` names
        no tool.
        """
        with _workflow_tool_errors():
            tool = application_services().workflow_tools.describe(
                ctx.active_workspace_id, tool_id=workflow_tool_id, require_available=True
            )
        return WorkflowToolResponse.model_validate(tool)

    @endpoint(
        context="workspace",
        op="set.workflow_tool",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Replace a workflow tool",
        examples=(
            Example(
                title="Rename the summarizer",
                input={
                    "workflow_tool_id": "<workflow_tool_id>",
                    "name": "summarizer-v2",
                    "label": "Summarizer v2",
                    "icon": {"background": "#252525", "content": "\U0001f4dd"},
                    "description": "Summarize a document",
                    "parameters": [],
                },
            ),
        ),
        requirements=_MANAGE,
        body=WorkflowToolSetPayload,
        returns=(HTTPStatus.OK, WorkflowToolResponse, "Workflow tool replaced"),
    )
    def put(self, ctx: RequestContext, workspace_id: str, workflow_tool_id: str, *, body: WorkflowToolSetPayload):
        """Replace a workflow tool.

        Full replace: name, label, icon, description, parameters, privacy
        policy, and labels become the request's. The tool keeps backing the
        same workflow app. Answers 404 when `workflow_tool_id` names no tool
        and 400 for a duplicate name or an app whose published workflow is
        gone.
        """
        with _workflow_tool_errors():
            tool = application_services().workflow_tools.publish(
                ctx.active_workspace_id, ExistingWorkflowTool(workflow_tool_id), _settings(body)
            )
        return WorkflowToolResponse.model_validate(tool)

    @endpoint(
        context="workspace",
        op="delete.workflow_tool",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        effect=Effect.DESTRUCTIVE,
        summary="Unpublish a workflow tool",
        examples=(Example(title="Remove the summarizer", input={"workflow_tool_id": "<workflow_tool_id>"}),),
        requirements=_MANAGE,
        returns=(HTTPStatus.OK, SimpleResultResponse, "Workflow tool deleted"),
    )
    def delete(self, ctx: RequestContext, workspace_id: str, workflow_tool_id: str):
        """Unpublish a workflow tool.

        Apps that used the tool lose it; the workflow app itself is
        untouched. Answers 404 when `workflow_tool_id` names no tool.
        """
        with _workflow_tool_errors():
            application_services().workflow_tools.delete(
                ctx.active_workspace_id, workflow_tool_id, require_available=True
            )
        return SimpleResultResponse(result="success")
