"""Console workflow publication, conversion, and version metadata."""

from collections.abc import Generator
from contextlib import contextmanager
from typing import Literal

from flask import abort, request
from flask_restx import Resource
from pydantic import BaseModel, Field
from werkzeug.exceptions import BadRequest, Forbidden, NotFound, ServiceUnavailable

from controllers.common.controller_schemas import WorkflowListQuery, WorkflowUpdatePayload
from controllers.common.errors import InvalidArgumentError
from controllers.common.fields import NewAppResponse
from controllers.common.rbac import PlainApp, RBACCheck
from controllers.common.schema import query_params_from_model, register_response_schema_models, register_schema_models
from controllers.console import console_ns
from controllers.console.app.admission import console_app_admission
from controllers.console.app.error import (
    RESTORE_SOURCE_WORKFLOW_MUST_BE_PUBLISHED_MESSAGE,
    DraftWorkflowNotSync,
    TriggerNodeLimitExceededError,
)
from controllers.console.error import PaidPlanRequiredError
from controllers.console.flask_admission import console_account_admission
from controllers.console.wraps import (
    edit_permission_required,
    evaluation_edition_required,
    model_validate,
    rbac_permission_required,
)
from domain.rbac.permissions import RBACPermission
from enums import WorkflowKind
from enums.app import AppMode
from extensions.ext_application_services import application_services
from fields.base import ResponseModel
from fields.workflow_version_fields import (
    WorkflowPaginationResponse,
    WorkflowPublishResponse,
    WorkflowResponse,
    WorkflowRestoreResponse,
)
from libs.external_api import error_responses
from libs.helper import TimestampField, dump_response
from machinery.context import AppRequestContext, RequestContext
from services.errors.app import DraftChangedError, IsDraftWorkflowError, WorkflowNotFoundError
from services.errors.app import TriggerNodeLimitExceededError as TriggerNodeLimitExceededServiceError
from services.errors.evaluation import (
    EvaluationDisabledError,
    EvaluationEntitlementUnavailableError,
    EvaluationPlanRequiredError,
)
from services.errors.workflow_service import DraftWorkflowDeletionError, WorkflowInUseError
from services.workflow.publication_contracts import PublishVersion, WorkflowAuthorMismatchError
from services.workflow.tool_credentials import WorkflowToolEndUserAuthError
from services.workflow_test_credentials import BUILDER_EDIT_ROLES

_MODES = (AppMode.ADVANCED_CHAT, AppMode.WORKFLOW)
_VIEW = RBACCheck(RBACPermission.APP_VIEW_LAYOUT, PlainApp())
_RELEASE = RBACCheck(RBACPermission.APP_RELEASE_AND_VERSION, PlainApp())
_EDIT = RBACCheck(RBACPermission.APP_EDIT, PlainApp())


class PublishWorkflowPayload(BaseModel):
    marked_name: str | None = Field(default=None, max_length=20)
    marked_comment: str | None = Field(default=None, max_length=100)


class ConvertToWorkflowPayload(BaseModel):
    name: str | None = None
    icon_type: str | None = None
    icon: str | None = None
    icon_background: str | None = None


class WorkflowKindConvertQuery(BaseModel):
    target_type: Literal["workflow", "evaluation"]


class WorkflowKindConvertResponse(ResponseModel):
    result: str
    workflow_id: str
    type: str
    kind: str
    updated_at: int


register_schema_models(
    console_ns,
    PublishWorkflowPayload,
    ConvertToWorkflowPayload,
    WorkflowKindConvertQuery,
    WorkflowListQuery,
    WorkflowUpdatePayload,
)
register_response_schema_models(
    console_ns,
    WorkflowResponse,
    WorkflowPaginationResponse,
    WorkflowPublishResponse,
    WorkflowKindConvertResponse,
    WorkflowRestoreResponse,
    NewAppResponse,
)


@contextmanager
def _evaluation_errors() -> Generator[None]:
    """Keep legacy Evaluation HTTP errors for either publication path and conversion."""
    try:
        yield
    except DraftChangedError as error:
        raise DraftWorkflowNotSync() from error
    except EvaluationDisabledError as error:
        raise NotFound() from error
    except EvaluationPlanRequiredError as error:
        raise PaidPlanRequiredError() from error
    except EvaluationEntitlementUnavailableError as error:
        raise ServiceUnavailable("Billing entitlement is temporarily unavailable.") from error


@console_ns.route("/apps/<uuid:app_id>/workflows/publish")
class PublishedWorkflowApi(Resource):
    @console_ns.doc("get_published_workflow")
    @console_ns.doc(description="Get published workflow for an application")
    @console_ns.doc(params={"app_id": "Application ID"})
    @console_ns.response(
        200,
        "Published workflow retrieved successfully, or null if not found",
        console_ns.models[WorkflowResponse.__name__],
    )
    @console_account_admission(allowed_roles=BUILDER_EDIT_ROLES, rbac_checks=[_VIEW])
    @console_app_admission(modes=_MODES)
    def get(self, context: RequestContext, app: AppRequestContext):
        """Get published workflow"""
        version = application_services().workflow_publication.active(app)
        return dump_response(WorkflowResponse, version) if version is not None else None

    @error_responses(PaidPlanRequiredError, TriggerNodeLimitExceededError, DraftWorkflowNotSync)
    @console_ns.expect(console_ns.models[PublishWorkflowPayload.__name__])
    @console_ns.response(200, "Workflow published successfully", console_ns.models[WorkflowPublishResponse.__name__])
    @console_account_admission(rbac_checks=[_RELEASE])
    @console_app_admission(modes=_MODES)
    @edit_permission_required
    @model_validate(PublishWorkflowPayload)
    def post(self, args: PublishWorkflowPayload, context: RequestContext, app: AppRequestContext):
        """Publish workflow"""
        with _evaluation_errors():
            try:
                receipt = application_services().workflow_publication.publish(
                    app,
                    context.account_id,
                    PublishVersion(
                        marked_name=args.marked_name or "", marked_comment=args.marked_comment or "", evaluation=False
                    ),
                )
            except WorkflowToolEndUserAuthError as error:
                raise BadRequest(str(error)) from error
            except TriggerNodeLimitExceededServiceError as error:
                raise TriggerNodeLimitExceededError(count=error.count, limit=error.limit) from error
        payload: dict[str, object] = {"result": "success", "created_at": TimestampField().format(receipt.created_at)}
        if receipt.warning:
            payload["warning"] = receipt.warning
        return payload


@console_ns.route("/apps/<uuid:app_id>/workflows/publish/evaluation")
class EvaluationPublishedWorkflowApi(Resource):
    @error_responses(PaidPlanRequiredError, DraftWorkflowNotSync)
    @console_ns.doc("publish_evaluation_workflow")
    @console_ns.doc(description="Publish the draft as a reusable evaluation workflow")
    @console_ns.doc(params={"app_id": "Application ID"})
    @console_ns.expect(console_ns.models[PublishWorkflowPayload.__name__])
    @console_ns.response(
        200,
        "Evaluation workflow published successfully",
        console_ns.models[WorkflowPublishResponse.__name__],
    )
    @evaluation_edition_required
    @console_account_admission(rbac_checks=[_RELEASE])
    @console_app_admission(modes=(AppMode.WORKFLOW,))
    @edit_permission_required
    @model_validate(PublishWorkflowPayload)
    def post(self, args: PublishWorkflowPayload, context: RequestContext, app: AppRequestContext):
        with _evaluation_errors():
            try:
                receipt = application_services().workflow_publication.publish(
                    app,
                    context.account_id,
                    PublishVersion(
                        marked_name=args.marked_name or "", marked_comment=args.marked_comment or "", evaluation=True
                    ),
                )
            except ValueError as error:
                raise BadRequest(str(error)) from error
        return dump_response(
            WorkflowPublishResponse, {"result": "success", "created_at": TimestampField().format(receipt.created_at)}
        )


@console_ns.route("/apps/<uuid:app_id>/workflows/convert-type")
class WorkflowKindConvertApi(Resource):
    @error_responses(PaidPlanRequiredError)
    @console_ns.doc("convert_published_workflow_kind")
    @console_ns.doc(description="Convert the active published workflow between standard and evaluation kinds")
    @console_ns.doc(params=query_params_from_model(WorkflowKindConvertQuery))
    @console_ns.response(
        200,
        "Workflow kind converted successfully",
        console_ns.models[WorkflowKindConvertResponse.__name__],
    )
    @evaluation_edition_required
    @console_account_admission(rbac_checks=[_RELEASE])
    @console_app_admission(modes=(AppMode.WORKFLOW,))
    @edit_permission_required
    def post(self, context: RequestContext, app: AppRequestContext):
        query = WorkflowKindConvertQuery.model_validate(request.args.to_dict(flat=True))
        target = WorkflowKind.EVALUATION if query.target_type == "evaluation" else WorkflowKind.STANDARD
        with _evaluation_errors():
            try:
                version = application_services().workflow_publication.convert_kind(app, context.account_id, target)
            except WorkflowNotFoundError as error:
                raise NotFound(str(error)) from error
            except ValueError as error:
                raise BadRequest(str(error)) from error
        return dump_response(
            WorkflowKindConvertResponse,
            {
                "result": "success",
                "workflow_id": version.workflow_id,
                "type": version.type,
                "kind": version.kind.value,
                "updated_at": TimestampField().format(version.updated_at),
            },
        )


@console_ns.route("/apps/<uuid:app_id>/convert-to-workflow")
class ConvertToWorkflowApi(Resource):
    @console_ns.expect(console_ns.models[ConvertToWorkflowPayload.__name__])
    @console_ns.doc("convert_to_workflow")
    @console_ns.doc(description="Convert application to workflow mode")
    @console_ns.doc(params={"app_id": "Application ID"})
    @console_ns.response(
        200,
        "Application converted to workflow successfully",
        console_ns.models[NewAppResponse.__name__],
    )
    @console_ns.response(400, "Application cannot be converted")
    @console_ns.response(403, "Permission denied")
    @console_account_admission()
    @console_app_admission(modes=(AppMode.CHAT, AppMode.COMPLETION))
    @edit_permission_required
    @rbac_permission_required(_EDIT)
    @model_validate(ConvertToWorkflowPayload)
    def post(self, payload: ConvertToWorkflowPayload, context: RequestContext, app: AppRequestContext):
        """
        Convert basic mode of chatbot app to workflow mode
        Convert expert mode of chatbot app to workflow mode
        Convert Completion App to Workflow App
        """
        result = application_services().workflow_publication.convert_app(
            app, context, payload.model_dump(exclude_none=True)
        )
        return dump_response(NewAppResponse, result)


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
    @console_account_admission(rbac_checks=[_VIEW])
    @edit_permission_required
    @console_app_admission(modes=_MODES)
    @model_validate(WorkflowListQuery)
    def get(self, args: WorkflowListQuery, context: RequestContext, app: AppRequestContext):
        """Get published workflows"""
        try:
            page = application_services().workflow_publication.page(
                app,
                context.account_id,
                page=args.page,
                limit=args.limit,
                user_id=args.user_id,
                named_only=args.named_only,
            )
        except WorkflowAuthorMismatchError as error:
            raise Forbidden() from error
        return dump_response(WorkflowPaginationResponse, page)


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
    @rbac_permission_required(_RELEASE)
    def post(self, context: RequestContext, app: AppRequestContext, workflow_id: str):
        try:
            receipt = application_services().workflow_publication.restore(app, context.account_id, workflow_id)
        except IsDraftWorkflowError as error:
            raise BadRequest(RESTORE_SOURCE_WORKFLOW_MUST_BE_PUBLISHED_MESSAGE) from error
        except WorkflowNotFoundError as error:
            raise NotFound(str(error)) from error
        except ValueError as error:
            raise BadRequest(str(error)) from error
        return {
            "result": "success",
            "hash": receipt.unique_hash,
            "updated_at": TimestampField().format(receipt.updated_at),
        }


@console_ns.route("/apps/<uuid:app_id>/workflows/<string:workflow_id>")
class WorkflowByIdApi(Resource):
    @console_ns.doc("update_workflow_by_id")
    @console_ns.doc(description="Update workflow by ID")
    @console_ns.doc(params={"app_id": "Application ID", "workflow_id": "Workflow ID"})
    @console_ns.expect(console_ns.models[WorkflowUpdatePayload.__name__])
    @console_ns.response(200, "Workflow updated successfully", console_ns.models[WorkflowResponse.__name__])
    @console_ns.response(404, "Workflow not found")
    @console_ns.response(403, "Permission denied")
    @console_account_admission()
    @console_app_admission(modes=_MODES)
    @edit_permission_required
    @rbac_permission_required(_EDIT)
    @model_validate(WorkflowUpdatePayload)
    def patch(self, args: WorkflowUpdatePayload, context: RequestContext, app: AppRequestContext, workflow_id: str):
        """Update workflow attributes"""
        fields = args.model_dump(exclude_none=True)
        if not fields:
            raise InvalidArgumentError("No valid fields to update")
        try:
            version = application_services().workflow_publication.update(app, context.account_id, workflow_id, fields)
        except WorkflowNotFoundError as error:
            raise NotFound(str(error)) from error
        return dump_response(WorkflowResponse, version)

    @console_account_admission()
    @console_app_admission(modes=_MODES)
    @edit_permission_required
    @rbac_permission_required(_EDIT)
    @console_ns.response(204, "Workflow deleted successfully")
    def delete(self, context: RequestContext, app: AppRequestContext, workflow_id: str):
        """Delete workflow"""
        try:
            application_services().workflow_publication.delete(app, context.account_id, workflow_id)
        except (WorkflowInUseError, DraftWorkflowDeletionError) as error:
            abort(400, description=str(error))
        except WorkflowNotFoundError as error:
            raise NotFound(str(error)) from error
        return None, 204
