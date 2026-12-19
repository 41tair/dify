import json
import logging
from typing import Any, Literal

from flask import abort, request
from flask_restx import Resource
from pydantic import (
    BaseModel,
    Field,
    RootModel,
    field_validator,
)
from sqlalchemy.orm import sessionmaker
from werkzeug.exceptions import BadRequest, NotFound, ServiceUnavailable

from configs import dify_config
from controllers.common.controller_schemas import DefaultBlockConfigQuery, WorkflowUpdatePayload
from controllers.common.errors import InvalidArgumentError
from controllers.common.fields import NewAppResponse, SimpleResultResponse
from controllers.common.rbac import PlainApp, RBACCheck
from controllers.common.schema import (
    query_params_from_model,
    register_response_schema_models,
    register_schema_models,
)
from controllers.console import console_ns
from controllers.console.app.admission import console_app_admission
from controllers.console.app.error import (
    TriggerNodeLimitExceededError,
)
from controllers.console.app.permission_keys import get_app_permission_keys
from controllers.console.app.workflow_versions import PublishedWorkflowQuery
from controllers.console.app.wraps import get_app_model
from controllers.console.error import PaidPlanRequiredError
from controllers.console.flask_admission import console_account_admission
from controllers.console.wraps import (
    RBACPermission,
    account_initialization_required,
    edit_permission_required,
    evaluation_edition_required,
    model_validate,
    rbac_permission_required,
    setup_required,
    with_current_tenant_id,
    with_current_user,
)
from core.db.session_factory import session_factory
from extensions.ext_application_services import application_services
from extensions.ext_database import db
from extensions.ext_redis import redis_client
from fields.base import ResponseModel
from fields.conversation_variable_fields import WorkflowConversationVariableResponse
from fields.workflow_version_fields import (
    PipelineVariableResponse,
    WorkflowEnvironmentVariableResponse,
    WorkflowResponse,
    WorkflowResponseSource,
)
from libs.datetime_utils import naive_utc_now
from libs.external_api import error_responses
from libs.helper import TimestampField, dump_response
from libs.login import login_required
from machinery.context import AppRequestContext, RequestContext
from models import Account, App
from models.model import AppMode
from models.workflow import WorkflowKind
from repositories.workflow_collaboration_repository import WORKFLOW_ONLINE_USERS_PREFIX
from services.app.access import resolve_app_access_filter
from services.errors.app import TriggerNodeLimitExceededError as TriggerNodeLimitExceededServiceError
from services.errors.app import WorkflowNotFoundError
from services.errors.evaluation import (
    EvaluationDisabledError,
    EvaluationEntitlementUnavailableError,
    EvaluationPlanRequiredError,
)
from services.workflow.reference import WorkflowRef
from services.workflow.tool_credentials import WorkflowToolEndUserAuthError
from services.workflow_service import DraftWorkflowDeletionError, WorkflowInUseError, WorkflowService
from services.workflow_variable_reference_validator import advisory_variable_reference_warning

logger = logging.getLogger(__name__)


MAX_WORKFLOW_ONLINE_USERS_REQUEST_IDS = 1000
WORKFLOW_ONLINE_USERS_REDIS_BATCH_SIZE = 50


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


class WorkflowOnlineUsersPayload(BaseModel):
    app_ids: list[str] = Field(default_factory=list, description="App IDs")

    @field_validator("app_ids")
    @classmethod
    def normalize_app_ids(cls, app_ids: list[str]) -> list[str]:
        return list(dict.fromkeys(app_id.strip() for app_id in app_ids if app_id.strip()))


class WorkflowOnlineUser(ResponseModel):
    user_id: str
    username: str
    avatar: str | None = None


class WorkflowOnlineUsersByApp(ResponseModel):
    app_id: str
    users: list[WorkflowOnlineUser]


class WorkflowOnlineUsersResponse(ResponseModel):
    data: list[WorkflowOnlineUsersByApp]


class WorkflowPublishResponse(ResponseModel):
    result: str
    created_at: int
    warning: str | None = Field(
        default=None,
        description="Advisory warning for variable references that can read a skipped branch. Publish still succeeds.",
    )


class WorkflowKindConvertResponse(ResponseModel):
    result: str
    workflow_id: str
    type: str
    kind: str
    updated_at: int


class DefaultBlockConfigItemResponse(ResponseModel):
    type: str
    config: dict[str, Any]


class DefaultBlockConfigsResponse(RootModel[list[DefaultBlockConfigItemResponse]]):
    pass


class DefaultBlockConfigResponse(RootModel[dict[str, Any]]):
    root: dict[str, Any]


register_schema_models(
    console_ns,
    PublishWorkflowPayload,
    DefaultBlockConfigQuery,
    ConvertToWorkflowPayload,
    WorkflowKindConvertQuery,
    WorkflowUpdatePayload,
    WorkflowOnlineUsersPayload,
)
register_response_schema_models(
    console_ns,
    WorkflowConversationVariableResponse,
    PipelineVariableResponse,
    WorkflowEnvironmentVariableResponse,
    WorkflowResponse,
    WorkflowOnlineUser,
    WorkflowOnlineUsersByApp,
    WorkflowOnlineUsersResponse,
    WorkflowPublishResponse,
    WorkflowKindConvertResponse,
    DefaultBlockConfigsResponse,
    DefaultBlockConfigResponse,
    NewAppResponse,
    SimpleResultResponse,
)


@console_ns.route("/apps/<uuid:app_id>/workflows/publish")
class PublishedWorkflowApi(PublishedWorkflowQuery):
    @error_responses(PaidPlanRequiredError, TriggerNodeLimitExceededError)
    @console_ns.expect(console_ns.models[PublishWorkflowPayload.__name__])
    @console_ns.response(200, "Workflow published successfully", console_ns.models[WorkflowPublishResponse.__name__])
    @setup_required
    @login_required
    @account_initialization_required
    @rbac_permission_required(RBACCheck(RBACPermission.APP_RELEASE_AND_VERSION, PlainApp()))
    @get_app_model(mode=[AppMode.ADVANCED_CHAT, AppMode.WORKFLOW])
    @with_current_user
    @edit_permission_required
    @model_validate(PublishWorkflowPayload)
    def post(self, args: PublishWorkflowPayload, current_user: Account, app_model: App):
        """
        Publish workflow
        """

        workflow_service = WorkflowService()
        with session_factory.get_session_maker().begin() as session:
            try:
                workflow = workflow_service.publish_workflow(
                    session=session,
                    app_model=app_model,
                    account=current_user,
                    marked_name=args.marked_name or "",
                    marked_comment=args.marked_comment or "",
                )
            except WorkflowToolEndUserAuthError as exc:
                raise BadRequest(str(exc)) from exc
            except EvaluationDisabledError as exc:
                raise NotFound() from exc
            except EvaluationPlanRequiredError as exc:
                raise PaidPlanRequiredError() from exc
            except EvaluationEntitlementUnavailableError as exc:
                raise ServiceUnavailable("Billing entitlement is temporarily unavailable.") from exc
            except TriggerNodeLimitExceededServiceError as exc:
                raise TriggerNodeLimitExceededError(count=exc.count, limit=exc.limit) from exc

            # Update app_model within the same session to ensure atomicity
            app_model_in_session = session.get(App, app_model.id)
            if app_model_in_session:
                app_model_in_session.workflow_id = workflow.id
                app_model_in_session.updated_by = current_user.id
                app_model_in_session.updated_at = naive_utc_now()

            workflow_created_at = TimestampField().format(workflow.created_at)
            graph_text = workflow.graph

        warning = advisory_variable_reference_warning(graph_text)
        payload: dict[str, object] = {
            "result": "success",
            "created_at": workflow_created_at,
        }
        if warning:
            payload["warning"] = warning
        return payload


@console_ns.route("/apps/<uuid:app_id>/workflows/publish/evaluation")
class EvaluationPublishedWorkflowApi(Resource):
    @error_responses(PaidPlanRequiredError)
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
    @setup_required
    @login_required
    @account_initialization_required
    @rbac_permission_required(RBACCheck(RBACPermission.APP_RELEASE_AND_VERSION, PlainApp()))
    @get_app_model(mode=[AppMode.WORKFLOW])
    @with_current_user
    @edit_permission_required
    @model_validate(PublishWorkflowPayload)
    def post(self, args: PublishWorkflowPayload, current_user: Account, app_model: App):
        workflow_service = WorkflowService()
        try:
            created_at = workflow_service.publish_evaluation_workflow_for_app(
                app_model=app_model,
                account=current_user,
                marked_name=args.marked_name or "",
                marked_comment=args.marked_comment or "",
            )
        except ValueError as exc:
            raise BadRequest(str(exc)) from exc
        except EvaluationDisabledError as exc:
            raise NotFound() from exc
        except EvaluationPlanRequiredError as exc:
            raise PaidPlanRequiredError() from exc
        except EvaluationEntitlementUnavailableError as exc:
            raise ServiceUnavailable("Billing entitlement is temporarily unavailable.") from exc

        response = {"result": "success", "created_at": TimestampField().format(created_at)}
        return dump_response(WorkflowPublishResponse, response)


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
    @setup_required
    @login_required
    @account_initialization_required
    @rbac_permission_required(RBACCheck(RBACPermission.APP_RELEASE_AND_VERSION, PlainApp()))
    @get_app_model(mode=[AppMode.WORKFLOW])
    @with_current_user
    @edit_permission_required
    def post(self, current_user: Account, app_model: App):
        query = WorkflowKindConvertQuery.model_validate(request.args.to_dict(flat=True))
        target_kind = WorkflowKind.EVALUATION if query.target_type == "evaluation" else WorkflowKind.STANDARD

        try:
            workflow_id, workflow_type, kind, updated_at = WorkflowService().convert_published_workflow_kind_for_app(
                app_model=app_model, target_kind=target_kind, account=current_user
            )
        except WorkflowNotFoundError as exc:
            raise NotFound(str(exc)) from exc
        except ValueError as exc:
            raise BadRequest(str(exc)) from exc
        except EvaluationDisabledError as exc:
            raise NotFound() from exc
        except EvaluationPlanRequiredError as exc:
            raise PaidPlanRequiredError() from exc
        except EvaluationEntitlementUnavailableError as exc:
            raise ServiceUnavailable("Billing entitlement is temporarily unavailable.") from exc

        response = {
            "result": "success",
            "workflow_id": workflow_id,
            "type": workflow_type,
            "kind": kind,
            "updated_at": TimestampField().format(updated_at),
        }
        return dump_response(WorkflowKindConvertResponse, response)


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
    @setup_required
    @login_required
    @account_initialization_required
    @get_app_model(mode=[AppMode.CHAT, AppMode.COMPLETION])
    @with_current_user
    @with_current_tenant_id
    @edit_permission_required
    @rbac_permission_required(RBACCheck(RBACPermission.APP_EDIT, PlainApp()))
    @model_validate(ConvertToWorkflowPayload)
    def post(self, payload: ConvertToWorkflowPayload, current_tenant_id: str, current_user: Account, app_model: App):
        """
        Convert basic mode of chatbot app to workflow mode
        Convert expert mode of chatbot app to workflow mode
        Convert Completion App to Workflow App
        """
        args = payload.model_dump(exclude_none=True)

        # convert to workflow mode
        workflow_service = WorkflowService()
        new_app_model = workflow_service.convert_to_workflow(
            app_model=app_model, account=current_user, args=args, session=db.session()
        )

        # return app id
        return {
            "new_app_id": new_app_model.id,
            "permission_keys": get_app_permission_keys(str(current_tenant_id), current_user.id, str(new_app_model.id)),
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
    @setup_required
    @login_required
    @account_initialization_required
    @get_app_model(mode=[AppMode.ADVANCED_CHAT, AppMode.WORKFLOW])
    @with_current_user
    @edit_permission_required
    @rbac_permission_required(RBACCheck(RBACPermission.APP_EDIT, PlainApp()))
    @model_validate(WorkflowUpdatePayload)
    def patch(self, args: WorkflowUpdatePayload, current_user: Account, app_model: App, workflow_id: str):
        """
        Update workflow attributes
        """

        # Prepare update data
        update_data = {}
        if args.marked_name is not None:
            update_data["marked_name"] = args.marked_name
        if args.marked_comment is not None:
            update_data["marked_comment"] = args.marked_comment

        if not update_data:
            raise InvalidArgumentError("No valid fields to update")

        workflow_service = WorkflowService()
        workflow_ref = WorkflowRef(app_model.tenant_id, app_model.id, workflow_id)

        # Create a session and manage the transaction
        with sessionmaker(db.engine, expire_on_commit=False).begin() as session:
            workflow = workflow_service.update_workflow(
                session=session,
                account_id=current_user.id,
                data=update_data,
                workflow_ref=workflow_ref,
            )

            if not workflow:
                raise NotFound("Workflow not found")

            response = dump_response(WorkflowResponse, WorkflowResponseSource(workflow, session=session))

        return response

    @setup_required
    @login_required
    @account_initialization_required
    @get_app_model(mode=[AppMode.ADVANCED_CHAT, AppMode.WORKFLOW])
    @with_current_user
    @edit_permission_required
    @rbac_permission_required(RBACCheck(RBACPermission.APP_EDIT, PlainApp()))
    @console_ns.response(204, "Workflow deleted successfully")
    def delete(self, current_user: Account, app_model: App, workflow_id: str):
        """
        Delete workflow
        """
        workflow_service = WorkflowService()
        workflow_ref = WorkflowRef(app_model.tenant_id, app_model.id, workflow_id)

        # Create a session and manage the transaction
        with sessionmaker(db.engine).begin() as session:
            try:
                retirement_candidates = workflow_service.delete_workflow(
                    session=session,
                    workflow_ref=workflow_ref,
                )
            except WorkflowInUseError as e:
                abort(400, description=str(e))
            except DraftWorkflowDeletionError as e:
                abort(400, description=str(e))
            except ValueError as e:
                raise NotFound(str(e)) from e

        application_services().workflow_agent_retirement.retire_unowned(
            tenant_id=app_model.tenant_id,
            agent_ids=retirement_candidates,
            account_id=current_user.id,
        )
        return None, 204


@console_ns.route("/apps/workflows/online-users")
class WorkflowOnlineUsersApi(Resource):
    @console_ns.expect(console_ns.models[WorkflowOnlineUsersPayload.__name__])
    @console_ns.response(
        200,
        "Workflow online users retrieved successfully",
        console_ns.models[WorkflowOnlineUsersResponse.__name__],
    )
    @console_ns.doc("get_workflow_online_users")
    @console_ns.doc(description="Get workflow online users")
    @setup_required
    @login_required
    @account_initialization_required
    @with_current_user
    @with_current_tenant_id
    @model_validate(WorkflowOnlineUsersPayload)
    def post(self, args: WorkflowOnlineUsersPayload, current_tenant_id: str, current_user: Account):
        app_ids = args.app_ids
        if len(app_ids) > MAX_WORKFLOW_ONLINE_USERS_REQUEST_IDS:
            raise BadRequest(f"Maximum {MAX_WORKFLOW_ONLINE_USERS_REQUEST_IDS} app_ids are allowed per request.")

        if not app_ids:
            return {"data": []}

        access_filter = None
        if dify_config.RBAC_ENABLED:
            access_filter = resolve_app_access_filter(current_tenant_id, current_user.id)
        workflow_service = WorkflowService()
        with session_factory.create_session() as session:
            app_maintainers = workflow_service.get_tenant_app_maintainers(app_ids, current_tenant_id, session=session)

        accessible_app_ids = set(app_maintainers)
        if access_filter is not None:
            accessible_app_ids = {
                app_id
                for app_id, maintainer in app_maintainers.items()
                if access_filter.is_app_accessible(app_id, maintainer, current_user.id)
            }
        ordered_accessible_app_ids = [app_id for app_id in app_ids if app_id in accessible_app_ids]

        users_json_by_app_id: dict[str, Any] = {}
        for start_index in range(0, len(ordered_accessible_app_ids), WORKFLOW_ONLINE_USERS_REDIS_BATCH_SIZE):
            app_id_batch = ordered_accessible_app_ids[
                start_index : start_index + WORKFLOW_ONLINE_USERS_REDIS_BATCH_SIZE
            ]
            pipe = redis_client.pipeline(transaction=False)
            for app_id in app_id_batch:
                pipe.hgetall(f"{WORKFLOW_ONLINE_USERS_PREFIX}{app_id}")

            users_json_batch = pipe.execute()
            for app_id, users_json in zip(app_id_batch, users_json_batch, strict=False):
                users_json_by_app_id[app_id] = users_json

        users_by_app_id: dict[str, list[dict[str, str]]] = {}
        account_ids: list[str] = []
        for app_id in ordered_accessible_app_ids:
            users_json = users_json_by_app_id.get(app_id, {})

            users: list[dict[str, str]] = []
            for _, user_info_json in users_json.items():
                try:
                    user_info = json.loads(user_info_json)
                except Exception:
                    continue

                if not isinstance(user_info, dict):
                    continue

                user_id = user_info.get("user_id")
                username = user_info.get("username")
                if not isinstance(user_id, str) or not isinstance(username, str):
                    continue

                users.append({"user_id": user_id, "username": username})
                account_ids.append(user_id)
            users_by_app_id[app_id] = users

        avatar_urls: dict[str, str] = {}
        if account_ids:
            try:
                avatar_urls = application_services().accounts.avatar.resolve_current_for_accounts(
                    account_ids=tuple(dict.fromkeys(account_ids))
                )
            except Exception:
                logger.warning("Failed to resolve workflow online user avatars", exc_info=True)
        results = [
            {
                "app_id": app_id,
                "users": [{**user, "avatar": avatar_urls.get(user["user_id"])} for user in users_by_app_id[app_id]],
            }
            for app_id in ordered_accessible_app_ids
        ]

        return WorkflowOnlineUsersResponse.model_validate({"data": results}).model_dump(mode="json")
