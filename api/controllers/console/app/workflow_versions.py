"""Console editor history, current publication and restoration."""

from flask_restx import Resource
from werkzeug.exceptions import BadRequest, Forbidden, NotFound

from controllers.common.controller_schemas import WorkflowListQuery
from controllers.common.rbac import PlainApp, RBACCheck
from controllers.common.schema import query_params_from_model, register_response_schema_models, register_schema_models
from controllers.console import console_ns
from controllers.console.app.admission import console_app_admission
from controllers.console.app.error import AppNotFoundError
from controllers.console.flask_admission import console_account_admission
from controllers.console.wraps import RBACPermission, edit_permission_required, model_validate, rbac_permission_required
from enums.app import AppMode
from extensions.ext_application_services import application_services
from fields.base import ResponseModel
from fields.workflow_version_fields import WorkflowPaginationResponse, WorkflowResponse
from libs.helper import TimestampField, dump_response
from machinery.context import AppRequestContext, RequestContext
from services.errors.app import ConsoleAppNotFoundError, IsDraftWorkflowError, WorkflowNotFoundError
from services.workflow.version_contracts import RevisionKind, VersionAuthorForbiddenError, VersionQuery

RESTORE_SOURCE_WORKFLOW_MUST_BE_PUBLISHED_MESSAGE = "source workflow must be published"
_MODES = (AppMode.ADVANCED_CHAT, AppMode.WORKFLOW)


class WorkflowRestoreResponse(ResponseModel):
    result: str
    hash: str
    updated_at: int


register_schema_models(console_ns, WorkflowListQuery)
register_response_schema_models(console_ns, WorkflowResponse, WorkflowPaginationResponse, WorkflowRestoreResponse)


class PublishedWorkflowQuery(Resource):
    @console_ns.doc("get_published_workflow")
    @console_ns.doc(description="Get published workflow for an application")
    @console_ns.doc(params={"app_id": "Application ID"})
    @console_ns.response(
        200,
        "Published workflow retrieved successfully, or null if not found",
        console_ns.models[WorkflowResponse.__name__],
    )
    @console_account_admission()
    @edit_permission_required
    @rbac_permission_required(RBACCheck(RBACPermission.APP_VIEW_LAYOUT, PlainApp()))
    @console_app_admission(modes=_MODES)
    def get(self, context: RequestContext, app: AppRequestContext):
        """Return an admitted app's active version or JSON null when unpublished."""
        try:
            version = application_services().workflow_versions.queries.published(app)
        except ConsoleAppNotFoundError as exc:
            raise AppNotFoundError() from exc
        return dump_response(WorkflowResponse, version) if version else None


@console_ns.route("/apps/<uuid:app_id>/workflows")
class PublishedAllWorkflowApi(Resource):
    @console_ns.doc(params=query_params_from_model(WorkflowListQuery))
    @console_ns.doc("get_all_published_workflows")
    @console_ns.doc(description="Get all published workflows for an application")
    @console_ns.doc(params={"app_id": "Application ID"})
    @console_ns.response(
        200,
        "Published workflows retrieved successfully",
        console_ns.models[WorkflowPaginationResponse.__name__],
    )
    @console_account_admission(rbac_checks=[RBACCheck(RBACPermission.APP_VIEW_LAYOUT, PlainApp())])
    @edit_permission_required
    @console_app_admission(modes=_MODES)
    @model_validate(WorkflowListQuery)
    def get(self, args: WorkflowListQuery, context: RequestContext, app: AppRequestContext):
        """Return one editor page. Filtering by another user is forbidden."""
        try:
            items, more = application_services().workflow_versions.editor_history(
                app, context.account_id, VersionQuery(args.page, args.limit, args.named_only, args.user_id)
            )
        except VersionAuthorForbiddenError as exc:
            raise Forbidden() from exc
        except ConsoleAppNotFoundError as exc:
            raise AppNotFoundError() from exc
        return WorkflowPaginationResponse.model_validate(
            {"items": items, "page": args.page, "limit": args.limit, "has_more": more}
        ).model_dump(mode="json")


@console_ns.route("/apps/<uuid:app_id>/workflows/<string:workflow_id>/restore")
class DraftWorkflowRestoreApi(Resource):
    @console_ns.doc("restore_workflow_to_draft")
    @console_ns.doc(description="Restore a published workflow version into the draft workflow")
    @console_ns.doc(params={"app_id": "Application ID", "workflow_id": "Published workflow ID"})
    @console_ns.response(200, "Workflow restored successfully", console_ns.models[WorkflowRestoreResponse.__name__])
    @console_ns.response(400, "Source workflow must be published")
    @console_ns.response(404, "Workflow not found")
    @console_account_admission()
    @console_app_admission(modes=_MODES)
    @edit_permission_required
    @rbac_permission_required(RBACCheck(RBACPermission.APP_RELEASE_AND_VERSION, PlainApp()))
    def post(self, context: RequestContext, app: AppRequestContext, workflow_id: str):
        """Restore an admitted publication and return the graph hash used for the next editor save."""
        try:
            restored = application_services().workflow_versions.restore(
                app, workflow_id, context.account_id, RevisionKind.GRAPH
            )
        except ConsoleAppNotFoundError as exc:
            raise AppNotFoundError() from exc
        except IsDraftWorkflowError as exc:
            raise BadRequest(RESTORE_SOURCE_WORKFLOW_MUST_BE_PUBLISHED_MESSAGE) from exc
        except WorkflowNotFoundError as exc:
            raise NotFound(str(exc)) from exc
        except ValueError as exc:
            raise BadRequest(str(exc)) from exc
        return {
            "result": "success",
            "hash": restored.revision,
            "updated_at": TimestampField().format(restored.updated_at),
        }
