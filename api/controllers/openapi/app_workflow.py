"""Build routes on /openapi/v1 for workflow and advanced-chat apps: run history,
publishing, draft execution and environment variables."""

from __future__ import annotations

from http import HTTPStatus
from typing import Any, Final

from flask_restx import Resource
from werkzeug.exceptions import BadRequest, NotFound, ServiceUnavailable

from constants.oauth_bearer import Scope
from constants.personal_access_token import PersonalAccessTokenPolicy
from controllers.common.errors import PaidPlanRequiredError
from controllers.common.fields import SimpleResultResponse
from controllers.common.rbac import RBACPermission
from controllers.openapi import openapi_ns
from controllers.openapi._contract import Example, Kind, endpoint, op_of
from controllers.openapi._errors import (
    DraftChanged,
    DraftNotFound,
    EndUserAuthInTriggerWorkflow,
    EndUserAuthInWorkflowTool,
    EnvVariableNotFound,
    NodeNotFound,
    RunNotFound,
    SecretMaskNotSecret,
    SecretMaskUnknownId,
    ServiceApiDisabled,
    TestCredentialsNotReady,
    require_uuid,
)
from controllers.openapi._files import merge_files
from controllers.openapi._hints import cursor_after, next_page_hint
from controllers.openapi._models import (
    AdvancedChatNodeRunPayload,
    EnvVariableListResponse,
    EnvVariableRow,
    EnvVariableSetPayload,
    NodeRunPayload,
    PublishPayload,
    PublishResponse,
    RunListQuery,
    RunListResponse,
)
from controllers.openapi._upload import UploadParts
from controllers.openapi.app_release import RELEASE_GUARDS, VERSION_READ_GUARDS
from controllers.openapi.auth.admission import AppCallerContext
from controllers.openapi.auth.requirements import EDITOR_ROLES, Requirement, account_app_guards
from enums.app import GRAPH_MODES, AppMode
from extensions.ext_application_services import application_services
from fields.workflow_run_fields import (
    WorkflowRunDetailResponse,
    WorkflowRunNodeExecutionListResponse,
    WorkflowRunNodeExecutionResponse,
)
from libs.external_api import error_responses
from libs.helper import to_timestamp
from machinery.context import AppRequestContext, RequestContext
from services.errors.app import ConsoleAppNotFoundError, DraftChangedError
from services.errors.evaluation import (
    EvaluationDisabledError,
    EvaluationEntitlementUnavailableError,
    EvaluationPlanRequiredError,
)
from services.workflow.authoring import (
    MissingDraftNodeError,
    MissingEnvironmentVariableError,
    SecretMaskTypeError,
    UnknownMaskedSecretError,
)
from services.workflow.publication_contracts import PublishVersion
from services.workflow.run_queries import WorkflowRunListArgs, WorkflowRunSnapshot
from services.workflow.tool_credentials import (
    WorkflowToolEndUserAuthError,
    WorkflowTriggerEndUserAuthError,
)
from services.workflow.version_contracts import DraftMissingError
from services.workflow_test_credentials import TestCredentialNotReadyError

_RUN_READ_GUARDS: Final = account_app_guards(
    RBACPermission.APP_CREATE_AND_MANAGEMENT, scope=Scope.APPS_READ, roles=None, modes=GRAPH_MODES
)
_ENV_WRITE_GUARDS: Final = account_app_guards(
    RBACPermission.APP_EDIT, scope=Scope.WORKSPACE_WRITE, roles=EDITOR_ROLES, modes=GRAPH_MODES
)


def _require_run(ctx: RequestContext, app_id: str, run_id: str) -> WorkflowRunSnapshot:
    run = application_services().workflow_runs.get_workflow_run(
        ctx, app_id=app_id, run_id=require_uuid(run_id, not_found=RunNotFound)
    )
    if run is None:
        raise RunNotFound()
    return run


@openapi_ns.route("/apps/<string:app_id>/runs")
class AppRunListApi(Resource):
    @endpoint(
        context="workspace",
        op="get.run",
        pat_policy=PersonalAccessTokenPolicy.RESOURCE_CALLS,
        kind=Kind.OBJECT,
        summary="List runs of a workflow or advanced-chat app, newest first",
        examples=(
            Example(
                title="Latest failed runs from real use",
                input={"app_id": "<app_id>", "status": "failed", "triggered_from": "app-run"},
            ),
            Example(
                title="The latest draft test run of this app, by anyone",
                input={"app_id": "<app_id>", "triggered_from": "debugging", "limit": 1},
            ),
        ),
        requirements=_RUN_READ_GUARDS,
        query=RunListQuery,
        returns=(HTTPStatus.OK, RunListResponse, "Run list"),
    )
    def get(self, ctx: RequestContext, app_id: str, *, query: RunListQuery):
        args: WorkflowRunListArgs = {"limit": query.limit}
        if query.last_id is not None:
            args["last_id"] = query.last_id
        if query.status is not None:
            args["status"] = query.status
        pagination = application_services().workflow_runs.get_paginate_workflow_runs(
            ctx,
            app_id=app_id,
            args=args,
            triggered_from=query.triggered_from,
        )
        page = RunListResponse.model_validate(pagination)
        page.hints = next_page_hint(
            op=op_of(AppRunListApi.get),
            path_args={"app_id": app_id},
            query=query,
            page=cursor_after(last_id=page.data[-1].id if page.data else None, has_more=page.has_more),
        )
        return page


@openapi_ns.route("/apps/<string:app_id>/runs/<string:run_id>")
class AppRunDescribeApi(Resource):
    @endpoint(
        context="workspace",
        op="describe.run",
        grant_scope=Scope.OPENAPI_WRITE,
        pat_policy=PersonalAccessTokenPolicy.RESOURCE_CALLS,
        kind=Kind.OBJECT,
        summary="One run: inputs, outputs, error, tokens and timing",
        examples=(Example(title="Read one run", input={"app_id": "<app_id>", "run_id": "<run_id>"}),),
        requirements=_RUN_READ_GUARDS,
        returns=(HTTPStatus.OK, WorkflowRunDetailResponse, "Run detail"),
    )
    def get(self, ctx: RequestContext, app_id: str, run_id: str):
        run = _require_run(ctx, app_id, run_id)
        return WorkflowRunDetailResponse.model_validate(run)


@openapi_ns.route("/apps/<string:app_id>/runs/<string:run_id>/nodes")
class AppRunNodeListApi(Resource):
    @endpoint(
        context="workspace",
        op="get.run.node",
        grant_scope=Scope.OPENAPI_WRITE,
        pat_policy=PersonalAccessTokenPolicy.RESOURCE_CALLS,
        kind=Kind.OBJECT,
        summary="Each node step of a run, to find the one that failed",
        examples=(Example(title="Node steps of one run", input={"app_id": "<app_id>", "run_id": "<run_id>"}),),
        requirements=_RUN_READ_GUARDS,
        returns=(HTTPStatus.OK, WorkflowRunNodeExecutionListResponse, "Node steps"),
    )
    def get(self, ctx: RequestContext, app_id: str, run_id: str):
        run = _require_run(ctx, app_id, run_id)
        steps = application_services().workflow_runs.get_workflow_run_node_executions(ctx, app_id=app_id, run_id=run.id)
        return WorkflowRunNodeExecutionListResponse.model_validate({"data": steps})


@openapi_ns.route("/apps/<string:app_id>:publish")
class AppPublishApi(Resource):
    @error_responses(PaidPlanRequiredError, ServiceApiDisabled, DraftChanged)
    @endpoint(
        context="app_caller",
        op="publish.console_app",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Publish the draft as a new version and make the app use it",
        examples=(
            Example(title="Publish the draft", input={"app_id": "<app_id>"}),
            Example(
                title="Publish a named version",
                input={"app_id": "<app_id>", "marked_name": "v2", "marked_comment": "Adds a retry"},
            ),
        ),
        requirements=RELEASE_GUARDS,
        body=PublishPayload,
        returns=(HTTPStatus.OK, PublishResponse, "Published"),
    )
    def post(self, ctx: AppCallerContext, app_id: str, *, body: PublishPayload):
        try:
            version = application_services().workflow_publication.publish(
                ctx,
                ctx.caller_id,
                PublishVersion(marked_name=body.marked_name, marked_comment=body.marked_comment, evaluation=False),
            )
        except DraftChangedError as exc:
            raise DraftChanged("The draft changed during publication. Review it and retry.") from exc
        except ConsoleAppNotFoundError as exc:
            raise NotFound(str(exc)) from exc
        except WorkflowToolEndUserAuthError as exc:
            raise EndUserAuthInWorkflowTool(str(exc)) from exc
        except WorkflowTriggerEndUserAuthError as exc:
            raise EndUserAuthInTriggerWorkflow(str(exc)) from exc
        except ValueError as exc:
            raise BadRequest(str(exc)) from exc
        except EvaluationDisabledError as exc:
            raise NotFound() from exc
        except EvaluationPlanRequiredError as exc:
            raise PaidPlanRequiredError() from exc
        except EvaluationEntitlementUnavailableError as exc:
            raise ServiceUnavailable("Billing entitlement is temporarily unavailable.") from exc
        return PublishResponse(
            version_id=version.version_id,
            created_at=to_timestamp(version.created_at),
            warning=version.warning,
        )


@openapi_ns.route("/apps/<string:app_id>/env")
class AppEnvListApi(Resource):
    @endpoint(
        context="app",
        op="get.console_app.env",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Environment variables of the draft. Each has an id, which set and delete take, "
        "and a name, which nodes use. Secrets with a value are masked; empty secrets read as empty",
        examples=(Example(title="List environment variables", input={"app_id": "<app_id>"}),),
        requirements=VERSION_READ_GUARDS,
        returns=(HTTPStatus.OK, EnvVariableListResponse, "Environment variables"),
    )
    def get(self, ctx: AppRequestContext, app_id: str):
        try:
            rows = application_services().workflow_authoring.environment(ctx)
        except DraftMissingError as exc:
            raise DraftNotFound() from exc
        return EnvVariableListResponse(data=[EnvVariableRow.model_validate(row, from_attributes=True) for row in rows])


@openapi_ns.route("/apps/<string:app_id>/env/<string:env_id>")
class AppEnvItemApi(Resource):
    @endpoint(
        context="app_caller",
        op="set.console_app.env",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Add or replace one environment variable of the draft, keyed by its id from get console_app env, "
        "not its name. A new id (e.g. a fresh UUID) adds a variable. Others are left alone",
        examples=(
            Example(
                title="Set an API key as a secret",
                input={
                    "app_id": "<app_id>",
                    "env_id": "<env_id>",
                    "name": "API_KEY",
                    "value_type": "secret",
                    "value": "sk-...",
                },
            ),
        ),
        requirements=_ENV_WRITE_GUARDS,
        body=EnvVariableSetPayload,
        returns=(HTTPStatus.OK, SimpleResultResponse, "Variable set"),
    )
    def put(self, ctx: AppCallerContext, app_id: str, env_id: str, *, body: EnvVariableSetPayload):
        try:
            application_services().workflow_authoring.set_variable(
                ctx, ctx.caller_id, env_id, body.model_dump(mode="json")
            )
        except DraftMissingError as exc:
            raise DraftNotFound() from exc
        except SecretMaskTypeError as exc:
            raise SecretMaskNotSecret() from exc
        except UnknownMaskedSecretError as exc:
            raise SecretMaskUnknownId() from exc
        except ValueError as exc:
            raise BadRequest(str(exc)) from exc
        return SimpleResultResponse(result="success")

    @endpoint(
        context="app_caller",
        op="delete.console_app.env",
        pat_policy=PersonalAccessTokenPolicy.WORKSPACE_OPERATIONS,
        kind=Kind.OBJECT,
        summary="Remove one environment variable from the draft, keyed by its id from get console_app env, "
        "not its name. Others are left alone",
        examples=(Example(title="Remove a variable", input={"app_id": "<app_id>", "env_id": "<env_id>"}),),
        requirements=_ENV_WRITE_GUARDS,
        returns=(HTTPStatus.OK, SimpleResultResponse, "Variable removed"),
    )
    def delete(self, ctx: AppCallerContext, app_id: str, env_id: str):
        try:
            application_services().workflow_authoring.delete_variable(ctx, ctx.caller_id, env_id)
        except DraftMissingError as exc:
            raise DraftNotFound() from exc
        except MissingEnvironmentVariableError as exc:
            raise EnvVariableNotFound() from exc
        except ValueError as exc:
            raise BadRequest(str(exc)) from exc
        return SimpleResultResponse(result="success")


def _node_run_guards(mode: AppMode) -> tuple[Requirement, ...]:
    return account_app_guards(RBACPermission.APP_TEST_AND_RUN, scope=Scope.APPS_RUN, roles=EDITOR_ROLES, modes=(mode,))


def run_draft_node(
    ctx: AppCallerContext, node_id: str, *, inputs: dict[str, Any], query: str, files: UploadParts | None = None
) -> WorkflowRunNodeExecutionResponse:
    try:
        execution = application_services().workflow_authoring.run_node(
            ctx,
            ctx.caller_id,
            node_id,
            inputs=lambda: merge_files(inputs, files, uploader=ctx.uploader),
            query=query,
        )
    except DraftMissingError as exc:
        raise DraftNotFound() from exc
    except MissingDraftNodeError as exc:
        raise NodeNotFound() from exc
    except ConsoleAppNotFoundError as exc:
        raise NotFound(str(exc)) from exc
    except TestCredentialNotReadyError as exc:
        raise TestCredentialsNotReady.listing(exc) from exc
    except ValueError as exc:
        raise BadRequest(str(exc)) from exc
    return WorkflowRunNodeExecutionResponse.model_validate(execution)


@openapi_ns.route("/apps/<string:app_id>/draft/workflow/nodes/<string:node_id>:run")
class WorkflowDraftNodeRunApi(Resource):
    @endpoint(
        context="app_caller",
        op="test.node.workflow",
        pat_policy=PersonalAccessTokenPolicy.RESOURCE_CALLS,
        kind=Kind.OBJECT,
        summary="Test one node of a workflow draft, reusing what the last draft run saved",
        examples=(
            Example(title="Test a node", input={"app_id": "<app_id>", "node_id": "<node_id>"}),
            Example(
                title="Test a node with an upstream value overridden",
                input={"app_id": "<app_id>", "node_id": "<node_id>", "inputs": {"#<llm_node_id>.text#": "Hello"}},
            ),
        ),
        requirements=_node_run_guards(AppMode.WORKFLOW),
        body=NodeRunPayload,
        returns=(HTTPStatus.OK, WorkflowRunNodeExecutionResponse, "Node execution"),
    )
    def post(self, ctx: AppCallerContext, app_id: str, node_id: str, *, body: NodeRunPayload):
        return run_draft_node(ctx, node_id, inputs=body.inputs, query="", files=body.files)


@openapi_ns.route("/apps/<string:app_id>/draft/advanced-chat/nodes/<string:node_id>:run")
class AdvancedChatDraftNodeRunApi(Resource):
    @endpoint(
        context="app_caller",
        op="test.node.advanced_chat",
        pat_policy=PersonalAccessTokenPolicy.RESOURCE_CALLS,
        kind=Kind.OBJECT,
        summary="Test one node of an advanced-chat draft, reusing what the last draft run saved",
        examples=(Example(title="Test a node", input={"app_id": "<app_id>", "node_id": "<node_id>", "query": "Hi"}),),
        requirements=_node_run_guards(AppMode.ADVANCED_CHAT),
        body=AdvancedChatNodeRunPayload,
        returns=(HTTPStatus.OK, WorkflowRunNodeExecutionResponse, "Node execution"),
    )
    def post(self, ctx: AppCallerContext, app_id: str, node_id: str, *, body: AdvancedChatNodeRunPayload):
        return run_draft_node(ctx, node_id, inputs=body.inputs, query=body.query, files=body.files)
