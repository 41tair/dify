"""Console draft workflow editing and unload beacons."""

from typing import Any, Literal, Self

from flask import abort, request
from flask_restx import Resource
from pydantic import BaseModel, ConfigDict, Field, model_validator
from werkzeug.exceptions import ServiceUnavailable

from controllers.common.errors import InvalidArgumentError
from controllers.common.fields import SimpleResultResponse
from controllers.common.rbac import PlainApp, RBACCheck
from controllers.common.schema import register_response_schema_models, register_schema_models
from controllers.console import console_ns
from controllers.console.app.admission import console_app_admission
from controllers.console.app.error import AppNotFoundError, DraftWorkflowNotExist, DraftWorkflowNotSync
from controllers.console.flask_admission import console_account_admission
from controllers.console.wraps import edit_permission_required, model_validate, rbac_permission_required
from domain.rbac.permissions import RBACPermission
from enums.app import AppMode
from extensions.ext_application_services import application_services
from fields.base import ResponseModel
from fields.workflow_version_fields import WorkflowResponse
from graphon.variables.exc import VariableError
from libs.external_api import error_responses
from libs.helper import TimestampField, dump_response
from machinery.context import AppRequestContext, RequestContext
from services.errors.app import ConsoleAppNotFoundError, WorkflowHashNotEqualError
from services.errors.workflow_service import WorkflowDraftInitializationBusyError
from services.workflow.draft_contracts import DraftSync, EmptyDraftError
from services.workflow_test_credentials import BUILDER_EDIT_ROLES

_MODES = (AppMode.ADVANCED_CHAT, AppMode.WORKFLOW)
_VIEW_LAYOUT = RBACCheck(RBACPermission.APP_VIEW_LAYOUT, PlainApp())


class SyncEnvironmentVariablePatchPayload(BaseModel):
    environment_variables: list[dict[str, Any]] = Field(default_factory=list)
    deleted_environment_variable_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_patch(self) -> Self:
        """Require stable, disjoint IDs so the service can merge the patch deterministically."""
        upsert_ids = [variable.get("id") for variable in self.environment_variables]
        if any(not isinstance(variable_id, str) or not variable_id for variable_id in upsert_ids):
            raise ValueError("patched environment variables require an id")
        if len(set(upsert_ids)) != len(upsert_ids):
            raise ValueError("patched environment variable ids must be unique")
        if any(not variable_id for variable_id in self.deleted_environment_variable_ids):
            raise ValueError("deleted environment variable ids must not be empty")
        if len(set(self.deleted_environment_variable_ids)) != len(self.deleted_environment_variable_ids):
            raise ValueError("deleted environment variable ids must be unique")
        if set(upsert_ids).intersection(self.deleted_environment_variable_ids):
            raise ValueError("an environment variable cannot be upserted and deleted in the same patch")
        return self


class SyncDraftWorkflowPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    graph: dict[str, Any]
    features: dict[str, Any]
    hash: str | None = None
    force: bool = Field(default=False, strict=True, description="Explicitly confirm saving an empty workflow graph.")
    is_collaborative: bool = Field(default=False, alias="_is_collaborative")
    environment_variable_patch: SyncEnvironmentVariablePatchPayload | None = None
    conversation_variables: list[dict[str, Any]] = Field(
        default_factory=list,
    )


class WorkflowFeatureTogglePayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    enabled: bool | None = None


class WorkflowSuggestedQuestionsAfterAnswerPayload(WorkflowFeatureTogglePayload):
    model: dict[str, Any] | None = None
    prompt: str | None = None


class WorkflowTextToSpeechPayload(WorkflowFeatureTogglePayload):
    language: str | None = None
    voice: str | None = None
    autoPlay: Literal["enabled", "disabled"] | None = None  # noqa: N815  # Public field name.


class WorkflowSensitiveWordAvoidancePayload(WorkflowFeatureTogglePayload):
    type: str | None = None
    config: dict[str, Any] | None = None


class WorkflowFileUploadTransferPayload(WorkflowFeatureTogglePayload):
    number_limits: int | None = None
    transfer_methods: list[str] | None = None


class WorkflowFileUploadImagePayload(WorkflowFileUploadTransferPayload):
    detail: str | None = None


class WorkflowFileUploadPreviewConfigPayload(BaseModel):
    mode: str | None = None
    file_type_list: list[str] | None = None


class WorkflowFileUploadPayload(WorkflowFeatureTogglePayload):
    allowed_file_types: list[str] | None = None
    allowed_file_extensions: list[str] | None = None
    allowed_file_upload_methods: list[str] | None = None
    number_limits: int | None = None
    image: WorkflowFileUploadImagePayload | None = None
    document: WorkflowFileUploadTransferPayload | None = None
    audio: WorkflowFileUploadTransferPayload | None = None
    video: WorkflowFileUploadTransferPayload | None = None
    custom: WorkflowFileUploadTransferPayload | None = None
    preview_config: WorkflowFileUploadPreviewConfigPayload | None = None
    fileUploadConfig: dict[str, Any] | None = None  # noqa: N815  # Public field name.


class WorkflowFeaturesConfigPayload(BaseModel):
    model_config = ConfigDict(extra="allow")

    opening_statement: str | None = None
    suggested_questions: list[str] | None = None
    suggested_questions_after_answer: WorkflowSuggestedQuestionsAfterAnswerPayload | None = None
    text_to_speech: WorkflowTextToSpeechPayload | None = None
    speech_to_text: WorkflowFeatureTogglePayload | None = None
    retriever_resource: WorkflowFeatureTogglePayload | None = None
    sensitive_word_avoidance: WorkflowSensitiveWordAvoidancePayload | None = None
    file_upload: WorkflowFileUploadPayload | None = None


class WorkflowFeaturesPayload(BaseModel):
    features: WorkflowFeaturesConfigPayload = Field(
        ...,
        description="Workflow feature configuration",
    )


class SyncDraftWorkflowResponse(ResponseModel):
    result: str
    hash: str
    updated_at: int


register_schema_models(
    console_ns,
    SyncDraftWorkflowPayload,
    WorkflowFeatureTogglePayload,
    WorkflowSuggestedQuestionsAfterAnswerPayload,
    WorkflowTextToSpeechPayload,
    WorkflowSensitiveWordAvoidancePayload,
    WorkflowFileUploadTransferPayload,
    WorkflowFileUploadImagePayload,
    WorkflowFileUploadPreviewConfigPayload,
    WorkflowFileUploadPayload,
    WorkflowFeaturesConfigPayload,
    WorkflowFeaturesPayload,
)
register_response_schema_models(console_ns, SyncDraftWorkflowResponse, WorkflowResponse, SimpleResultResponse)


@console_ns.route("/apps/<uuid:app_id>/workflows/draft")
class DraftWorkflowApi(Resource):
    @error_responses(DraftWorkflowNotExist)
    @console_ns.doc("get_draft_workflow")
    @console_ns.doc(description="Get draft workflow for an application")
    @console_ns.doc(params={"app_id": "Application ID"})
    @console_ns.response(
        200,
        "Draft workflow retrieved successfully",
        console_ns.models[WorkflowResponse.__name__],
    )
    @console_ns.response(404, "Draft workflow not found")
    @console_account_admission(allowed_roles=BUILDER_EDIT_ROLES, rbac_checks=[_VIEW_LAYOUT])
    @console_app_admission(modes=_MODES)
    def get(self, context: RequestContext, app: AppRequestContext):
        """Get draft workflow"""
        draft = application_services().workflow_drafts.read(app)
        if draft is None:
            raise DraftWorkflowNotExist()
        return dump_response(WorkflowResponse, draft)

    @error_responses(DraftWorkflowNotSync)
    @console_ns.doc("sync_draft_workflow")
    @console_ns.doc(description="Sync draft workflow configuration")
    @console_ns.expect(console_ns.models[SyncDraftWorkflowPayload.__name__])
    @console_ns.response(
        200,
        "Draft workflow synced successfully",
        console_ns.models[SyncDraftWorkflowResponse.__name__],
    )
    @console_ns.response(400, "Invalid workflow configuration")
    @console_ns.response(403, "Permission denied")
    # Writes hide inaccessible apps before checking the editor role and layout permission.
    @console_account_admission()
    @console_app_admission(modes=_MODES)
    @edit_permission_required
    @rbac_permission_required(_VIEW_LAYOUT)
    def post(self, context: RequestContext, app: AppRequestContext):
        """Sync draft workflow"""
        content_type = request.headers.get("Content-Type", "")

        if "application/json" in content_type:
            payload_data = request.get_json(silent=True)
            if not isinstance(payload_data, dict):
                raise InvalidArgumentError("Invalid JSON data")
            args_model = SyncDraftWorkflowPayload.model_validate(payload_data)
        elif "text/plain" in content_type:
            try:
                args_model = SyncDraftWorkflowPayload.model_validate_json(request.data)
            except ValueError as caught_error:
                raise InvalidArgumentError("Invalid JSON data") from caught_error
        else:
            abort(415)

        patch = args_model.environment_variable_patch
        command = DraftSync(
            graph=args_model.graph,
            features=args_model.features,
            unique_hash=args_model.hash,
            graph_only=args_model.is_collaborative,
            force=args_model.force,
            conversation_variables=args_model.conversation_variables,
            environment_variable_upserts=patch.environment_variables if patch else None,
            deleted_environment_variable_ids=patch.deleted_environment_variable_ids if patch else (),
        )
        try:
            receipt = application_services().workflow_drafts.sync(app, context.account_id, command)
        except ConsoleAppNotFoundError as error:
            raise AppNotFoundError(str(error)) from error
        except WorkflowHashNotEqualError as error:
            raise DraftWorkflowNotSync() from error
        except WorkflowDraftInitializationBusyError as error:
            raise ServiceUnavailable(str(error)) from error
        except (EmptyDraftError, VariableError) as error:
            raise InvalidArgumentError(description=str(error)) from error

        return dump_response(
            SyncDraftWorkflowResponse,
            {
                "result": "success",
                "hash": receipt.unique_hash,
                "updated_at": TimestampField().format(receipt.updated_at),
            },
        )


@console_ns.route("/apps/<uuid:app_id>/workflows/draft/features")
class WorkflowFeaturesApi(Resource):
    """Update draft workflow features."""

    @console_ns.expect(console_ns.models[WorkflowFeaturesPayload.__name__])
    @console_ns.doc("update_workflow_features")
    @console_ns.doc(description="Update draft workflow features")
    @console_ns.doc(params={"app_id": "Application ID"})
    @console_ns.response(
        200,
        "Workflow features updated successfully",
        console_ns.models[SimpleResultResponse.__name__],
    )
    @console_account_admission()
    @console_app_admission(modes=_MODES)
    @edit_permission_required
    @rbac_permission_required(_VIEW_LAYOUT)
    @model_validate(WorkflowFeaturesPayload)
    def post(self, args: WorkflowFeaturesPayload, context: RequestContext, app: AppRequestContext):
        features = args.features.model_dump(mode="json", exclude_unset=True)
        try:
            application_services().workflow_drafts.update_features(app, context.account_id, features)
        except ConsoleAppNotFoundError as error:
            raise AppNotFoundError(str(error)) from error
        return {"result": "success"}
