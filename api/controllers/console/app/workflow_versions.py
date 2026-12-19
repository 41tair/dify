"""Console editor history, current publication and restoration."""

from collections.abc import Callable
from functools import wraps
from typing import Concatenate

from flask import Response
from flask_restx import Resource
from werkzeug.exceptions import BadRequest, Forbidden, NotFound

from controllers.common.controller_schemas import WorkflowListQuery
from controllers.common.rbac import RBAC_CHECKS_ATTR, PlainApp, RBACCheck, RBACPermission, enforce_rbac_checks
from controllers.common.schema import query_params_from_model, register_response_schema_models, register_schema_models
from controllers.console import console_ns
from controllers.console.app.admission import console_app_admission
from controllers.console.app.error import RESTORE_SOURCE_WORKFLOW_MUST_BE_PUBLISHED_MESSAGE, AppNotFoundError
from controllers.console.flask_admission import console_account_admission
from controllers.console.wraps import model_validate
from enums.app import AppMode
from extensions.application_services.rbac import rbac_admission
from extensions.ext_application_services import application_services
from fields.workflow_version_fields import WorkflowPaginationResponse, WorkflowResponse, WorkflowRestoreResponse
from libs.helper import TimestampField, dump_response
from libs.login import current_account_with_tenant
from machinery.context import AppRequestContext, RequestContext
from services.errors.app import ConsoleAppNotFoundError, IsDraftWorkflowError, WorkflowNotFoundError
from services.workflow.version_contracts import RevisionKind, VersionAuthorForbiddenError, VersionQuery
from services.workflow_test_credentials import BUILDER_EDIT_ROLES

WORKFLOW_MODES = (AppMode.ADVANCED_CHAT, AppMode.WORKFLOW)
VIEW_LAYOUT = RBACCheck(RBACPermission.APP_VIEW_LAYOUT, PlainApp())
RELEASE = RBACCheck(RBACPermission.APP_RELEASE_AND_VERSION, PlainApp())


register_schema_models(console_ns, WorkflowListQuery)
register_response_schema_models(console_ns, WorkflowResponse, WorkflowPaginationResponse, WorkflowRestoreResponse)


def workflow_write_admission[T, **P, R](
    check: RBACCheck,
    *,
    modes: tuple[AppMode, ...] = WORKFLOW_MODES,
    rbac_before_app: bool = False,
) -> Callable[
    [Callable[Concatenate[T, RequestContext, AppRequestContext, P], R]],
    Callable[Concatenate[T, P], R | Response],
]:
    """Admit workflow writes before input validation.

    Only publication and kind conversion check RBAC before App visibility.
    All writes check the workspace editor role after visibility when RBAC is disabled.
    """
    checks = (check,)

    def decorate(
        view: Callable[Concatenate[T, RequestContext, AppRequestContext, P], R],
    ) -> Callable[Concatenate[T, P], R | Response]:
        @console_account_admission(rbac_checks=checks if rbac_before_app else None)
        @console_app_admission(modes=modes)
        @wraps(view)
        def admitted(
            self: T, context: RequestContext, app: AppRequestContext, /, *args: P.args, **kwargs: P.kwargs
        ) -> R:
            if not rbac_admission.enabled:
                if current_account_with_tenant().account.role not in BUILDER_EDIT_ROLES:
                    raise Forbidden()
            elif not rbac_before_app:
                enforce_rbac_checks(
                    tenant_id=context.active_workspace_id,
                    account_id=context.account_id,
                    checks=checks,
                    path_args=kwargs,
                )
            return view(self, context, app, *args, **kwargs)

        if not rbac_before_app:
            setattr(admitted, RBAC_CHECKS_ATTR, checks)
        return admitted

    return decorate


class PublishedWorkflowQuery(Resource):
    @console_ns.doc("get_published_workflow")
    @console_ns.doc(description="Get published workflow for an application")
    @console_ns.doc(params={"app_id": "Application ID"})
    @console_ns.response(
        200,
        "Published workflow retrieved successfully, or null if not found",
        console_ns.models[WorkflowResponse.__name__],
    )
    @console_account_admission(allowed_roles=BUILDER_EDIT_ROLES, rbac_checks=[VIEW_LAYOUT])
    @console_app_admission(modes=WORKFLOW_MODES)
    def get(self, context: RequestContext, app: AppRequestContext):
        """Get published workflow."""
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
    @console_account_admission(allowed_roles=BUILDER_EDIT_ROLES, rbac_checks=[VIEW_LAYOUT])
    @console_app_admission(modes=WORKFLOW_MODES)
    @model_validate(WorkflowListQuery)
    def get(self, args: WorkflowListQuery, context: RequestContext, app: AppRequestContext):
        """Get published workflows."""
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
    @workflow_write_admission(RELEASE)
    def post(self, context: RequestContext, app: AppRequestContext, workflow_id: str):
        # Restore an admitted publication and return the graph hash used for the next editor save.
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
