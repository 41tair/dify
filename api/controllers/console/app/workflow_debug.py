import logging
from collections.abc import Callable
from typing import Any, Literal
from uuid import UUID

from flask import request
from flask_restx import Resource
from pydantic import (
    BaseModel,
    Field,
    RootModel,
    field_validator,
)
from pydantic.json_schema import SkipJsonSchema
from werkzeug.exceptions import InternalServerError, NotFound

from controllers.common.fields import GeneratedAppResponse, SimpleResultResponse
from controllers.common.rbac import PlainApp, RBACCheck
from controllers.common.schema import (
    register_response_schema_model,
    register_response_schema_models,
    register_schema_models,
)
from controllers.common.trace_headers import get_external_trace_id
from controllers.console import console_ns
from controllers.console.app.admission import console_app_admission
from controllers.console.app.error import (
    AppNotFoundError,
    ConversationCompletedError,
)
from controllers.console.app.test_credentials import test_credential_errors
from controllers.console.flask_admission import console_account_admission
from controllers.console.wraps import (
    RBACPermission,
    edit_permission_required,
    model_validate,
    rbac_permission_required,
)
from controllers.web.error import InvokeRateLimitError as InvokeRateLimitHttpError
from core.plugin.impl.exc import PluginInvokeError
from core.workflow.nodes.human_input.entities import FormInputConfig, UserActionConfig
from enums.app import AppMode
from extensions.ext_application_services import application_services
from fields.base import ResponseModel
from fields.workflow_run_fields import (
    WorkflowRunNodeExecutionResponse,
)
from graphon.model_runtime.utils.encoders import jsonable_encoder
from libs import helper
from libs.external_api import error_responses
from libs.helper import dump_response, uuid_value
from machinery.context import AppRequestContext, RequestContext
from services.app.console_generation import DebugOutput
from services.errors import conversation
from services.errors.app import ConsoleAppNotFoundError
from services.errors.llm import InvokeRateLimitError
from services.workflow.debug import (
    ContainerKind,
    ContainerRun,
    DebugRunMissingError,
    DeliveryTest,
    FormSubmission,
    TriggerExecutionFailedError,
)

logger = logging.getLogger(__name__)
LISTENING_RETRY_IN = 2000
_TEST = RBACCheck(RBACPermission.APP_TEST_AND_RUN, PlainApp())
_VIEW = RBACCheck(RBACPermission.APP_VIEW_LAYOUT, PlainApp())
_MODES = (AppMode.ADVANCED_CHAT, AppMode.WORKFLOW)


class BaseWorkflowRunPayload(BaseModel):
    files: list[dict[str, Any]] | None = Field(default=None)


class AdvancedChatWorkflowRunPayload(BaseWorkflowRunPayload):
    inputs: dict[str, Any] | None = Field(default=None)
    query: str = ""
    conversation_id: str | None = None
    parent_message_id: str | None = None

    @field_validator("conversation_id", "parent_message_id")
    @classmethod
    def validate_uuid(cls, value: str | None) -> str | None:
        if value is None:
            return value
        return uuid_value(value)


class IterationNodeRunPayload(BaseModel):
    inputs: dict[str, Any] | None = Field(default=None)


class LoopNodeRunPayload(BaseModel):
    inputs: dict[str, Any] | None = Field(default=None)


class DraftWorkflowRunPayload(BaseWorkflowRunPayload):
    inputs: dict[str, Any]


class DraftWorkflowNodeRunPayload(BaseWorkflowRunPayload):
    inputs: dict[str, Any]
    query: str = ""


class WorkflowTriggerRunErrorResponse(ResponseModel):
    """400 body when a draft trigger run fails; ``error`` is omitted when there is nothing user-facing to say."""

    status: Literal["error"]
    error: str | SkipJsonSchema[None] = None


class HumanInputFormPreviewResponse(ResponseModel):
    form_id: str
    node_id: str
    node_title: str
    form_content: str
    inputs: list[FormInputConfig] = Field(default_factory=list)
    actions: list[UserActionConfig] = Field(default_factory=list)
    display_in_ui: bool | None = None
    form_token: str | None = None
    resolved_default_values: dict[str, Any] = Field(default_factory=dict)
    expiration_time: int | None = None


class HumanInputFormSubmitResponse(RootModel[dict[str, Any]]):
    root: dict[str, Any]


class EmptyObjectResponse(RootModel[dict[str, Any]]):
    root: dict[str, Any]


class DraftWorkflowTriggerRunPayload(BaseModel):
    node_id: str


class DraftWorkflowTriggerRunAllPayload(BaseModel):
    node_ids: list[str]


register_schema_models(
    console_ns,
    AdvancedChatWorkflowRunPayload,
    IterationNodeRunPayload,
    LoopNodeRunPayload,
    DraftWorkflowRunPayload,
    DraftWorkflowNodeRunPayload,
    DraftWorkflowTriggerRunPayload,
    DraftWorkflowTriggerRunAllPayload,
)
register_response_schema_model(console_ns, WorkflowRunNodeExecutionResponse)
register_response_schema_models(
    console_ns,
    WorkflowTriggerRunErrorResponse,
    HumanInputFormPreviewResponse,
    HumanInputFormSubmitResponse,
    EmptyObjectResponse,
    GeneratedAppResponse,
    SimpleResultResponse,
)


class HumanInputFormPreviewPayload(BaseModel):
    inputs: dict[str, Any] = Field(
        default_factory=dict,
        description="Values used to fill missing upstream variables referenced in form_content",
    )


class HumanInputFormPreviewSubmitPayload(BaseModel):
    form_inputs: dict[str, Any] = Field(
        ...,
        description="Values the user provides for the form's own fields",
    )
    inputs: dict[str, Any] = Field(
        ...,
        description="Values used to fill missing upstream variables referenced in form_content",
    )
    action: str = Field(..., description="Selected action ID")


class HumanInputDeliveryTestPayload(BaseModel):
    delivery_method_id: str = Field(..., description="Delivery method ID")
    inputs: dict[str, Any] = Field(
        default_factory=dict,
        description="Values used to fill missing upstream variables referenced in form_content",
    )


register_schema_models(
    console_ns,
    HumanInputFormPreviewPayload,
    HumanInputFormPreviewSubmitPayload,
    HumanInputDeliveryTestPayload,
)


def _trigger_response(poll: Callable[[], DebugOutput | None], *, node_only: bool = False):
    """Keep polling responses distinct from streams and redact only execution errors."""
    try:
        result = poll()
        if result is None:
            return {"status": "waiting", "retry_in": LISTENING_RETRY_IN}
        return result if node_only else helper.compact_generate_response(result)
    except PluginInvokeError as error:
        return {"status": "error", "error": error.to_user_friendly_error()}, 400
    except InvokeRateLimitError as error:
        if node_only:
            raise
        raise InvokeRateLimitHttpError(error.description) from error
    except TriggerExecutionFailedError:
        logger.exception("Error running draft workflow trigger")
        if node_only:
            return {"status": "error", "error": "An unexpected error occurred while running the node."}, 400
        return {"status": "error"}, 400


def _run_container(context: RequestContext, app: AppRequestContext, mode: AppMode, run: ContainerRun):
    """Start an iteration or loop after admission and preserve the existing conversation error translation."""
    try:
        response = application_services().workflow_debug.start(context, app, run, mode=mode)
        return helper.compact_generate_response(response)
    except conversation.ConversationNotExistsError as error:
        raise NotFound("Conversation Not Exists.") from error
    except conversation.ConversationCompletedError as error:
        raise ConversationCompletedError() from error
    except ValueError:
        raise
    except Exception as error:
        logger.exception("internal server error.")
        raise InternalServerError() from error


@console_ns.route("/apps/<uuid:app_id>/advanced-chat/workflows/draft/run")
class AdvancedChatDraftWorkflowRunApi(Resource):
    @error_responses(InvokeRateLimitHttpError)
    @console_ns.doc("run_advanced_chat_draft_workflow")
    @console_ns.doc(description="Run draft workflow for advanced chat application")
    @console_ns.doc(params={"app_id": "Application ID"})
    @console_ns.expect(console_ns.models[AdvancedChatWorkflowRunPayload.__name__])
    @console_ns.response(200, "Workflow run started successfully", console_ns.models[GeneratedAppResponse.__name__])
    @console_ns.response(400, "Invalid request parameters")
    @console_ns.response(403, "Permission denied")
    @console_account_admission()
    @rbac_permission_required(_TEST)
    @edit_permission_required
    @console_app_admission(modes=(AppMode.ADVANCED_CHAT,))
    @model_validate(AdvancedChatWorkflowRunPayload)
    @test_credential_errors
    def post(self, payload: AdvancedChatWorkflowRunPayload, context: RequestContext, app: AppRequestContext):
        """
        Run draft workflow
        """
        args = payload.model_dump(exclude_none=True)

        external_trace_id = get_external_trace_id(request)
        if external_trace_id:
            args["external_trace_id"] = external_trace_id

        try:
            response = application_services().workflow_debug.start(context, app, args, mode=AppMode.ADVANCED_CHAT)
            return helper.compact_generate_response(response)
        except conversation.ConversationNotExistsError as caught_error:
            raise NotFound("Conversation Not Exists.") from caught_error
        except conversation.ConversationCompletedError as caught_error:
            raise ConversationCompletedError() from caught_error
        except InvokeRateLimitError as ex:
            raise InvokeRateLimitHttpError(ex.description) from ex
        except ValueError:
            raise
        except Exception as caught_error:
            logger.exception("internal server error.")
            raise InternalServerError() from caught_error


@console_ns.route("/apps/<uuid:app_id>/advanced-chat/workflows/draft/iteration/nodes/<string:node_id>/run")
class AdvancedChatDraftRunIterationNodeApi(Resource):
    @console_ns.doc("run_advanced_chat_draft_iteration_node")
    @console_ns.doc(description="Run draft workflow iteration node for advanced chat")
    @console_ns.doc(params={"app_id": "Application ID", "node_id": "Node ID"})
    @console_ns.expect(console_ns.models[IterationNodeRunPayload.__name__])
    @console_ns.response(
        200,
        "Iteration node run started successfully",
        console_ns.models[GeneratedAppResponse.__name__],
    )
    @console_ns.response(403, "Permission denied")
    @console_ns.response(404, "Node not found")
    @console_account_admission()
    @rbac_permission_required(_TEST)
    @console_app_admission(modes=(AppMode.ADVANCED_CHAT,))
    @edit_permission_required
    @model_validate(IterationNodeRunPayload)
    @test_credential_errors
    def post(self, payload: IterationNodeRunPayload, context: RequestContext, app: AppRequestContext, node_id: str):
        """Run only validated inputs in the admitted draft container."""
        return _run_container(
            context, app, AppMode.ADVANCED_CHAT, ContainerRun(ContainerKind.ITERATION, node_id, payload.inputs)
        )


@console_ns.route("/apps/<uuid:app_id>/workflows/draft/iteration/nodes/<string:node_id>/run")
class WorkflowDraftRunIterationNodeApi(Resource):
    @console_ns.doc("run_workflow_draft_iteration_node")
    @console_ns.doc(description="Run draft workflow iteration node")
    @console_ns.doc(params={"app_id": "Application ID", "node_id": "Node ID"})
    @console_ns.expect(console_ns.models[IterationNodeRunPayload.__name__])
    @console_ns.response(
        200,
        "Workflow iteration node run started successfully",
        console_ns.models[GeneratedAppResponse.__name__],
    )
    @console_ns.response(403, "Permission denied")
    @console_ns.response(404, "Node not found")
    @console_account_admission()
    @rbac_permission_required(_TEST)
    @console_app_admission(modes=(AppMode.WORKFLOW,))
    @edit_permission_required
    @model_validate(IterationNodeRunPayload)
    @test_credential_errors
    def post(self, payload: IterationNodeRunPayload, context: RequestContext, app: AppRequestContext, node_id: str):
        """Run only validated inputs in the admitted draft container."""
        return _run_container(
            context, app, AppMode.WORKFLOW, ContainerRun(ContainerKind.ITERATION, node_id, payload.inputs)
        )


@console_ns.route("/apps/<uuid:app_id>/advanced-chat/workflows/draft/loop/nodes/<string:node_id>/run")
class AdvancedChatDraftRunLoopNodeApi(Resource):
    @console_ns.doc("run_advanced_chat_draft_loop_node")
    @console_ns.doc(description="Run draft workflow loop node for advanced chat")
    @console_ns.doc(params={"app_id": "Application ID", "node_id": "Node ID"})
    @console_ns.expect(console_ns.models[LoopNodeRunPayload.__name__])
    @console_ns.response(200, "Loop node run started successfully", console_ns.models[GeneratedAppResponse.__name__])
    @console_ns.response(403, "Permission denied")
    @console_ns.response(404, "Node not found")
    @console_account_admission()
    @rbac_permission_required(_TEST)
    @console_app_admission(modes=(AppMode.ADVANCED_CHAT,))
    @edit_permission_required
    @model_validate(LoopNodeRunPayload)
    @test_credential_errors
    def post(self, payload: LoopNodeRunPayload, context: RequestContext, app: AppRequestContext, node_id: str):
        """Run only validated inputs in the admitted draft container."""
        return _run_container(
            context, app, AppMode.ADVANCED_CHAT, ContainerRun(ContainerKind.LOOP, node_id, payload.inputs)
        )


@console_ns.route("/apps/<uuid:app_id>/workflows/draft/loop/nodes/<string:node_id>/run")
class WorkflowDraftRunLoopNodeApi(Resource):
    @console_ns.doc("run_workflow_draft_loop_node")
    @console_ns.doc(description="Run draft workflow loop node")
    @console_ns.doc(params={"app_id": "Application ID", "node_id": "Node ID"})
    @console_ns.expect(console_ns.models[LoopNodeRunPayload.__name__])
    @console_ns.response(
        200,
        "Workflow loop node run started successfully",
        console_ns.models[GeneratedAppResponse.__name__],
    )
    @console_ns.response(403, "Permission denied")
    @console_ns.response(404, "Node not found")
    @console_account_admission()
    @rbac_permission_required(_TEST)
    @console_app_admission(modes=(AppMode.WORKFLOW,))
    @edit_permission_required
    @model_validate(LoopNodeRunPayload)
    @test_credential_errors
    def post(self, payload: LoopNodeRunPayload, context: RequestContext, app: AppRequestContext, node_id: str):
        """Run only validated inputs in the admitted draft container."""
        return _run_container(context, app, AppMode.WORKFLOW, ContainerRun(ContainerKind.LOOP, node_id, payload.inputs))


@console_ns.route("/apps/<uuid:app_id>/advanced-chat/workflows/draft/human-input/nodes/<string:node_id>/form/preview")
class AdvancedChatDraftHumanInputFormPreviewApi(Resource):
    @console_ns.doc("get_advanced_chat_draft_human_input_form")
    @console_ns.doc(description="Get human input form preview for advanced chat workflow")
    @console_ns.doc(params={"app_id": "Application ID", "node_id": "Node ID"})
    @console_ns.expect(console_ns.models[HumanInputFormPreviewPayload.__name__])
    @console_ns.response(200, "Human input form preview", console_ns.models[HumanInputFormPreviewResponse.__name__])
    @console_account_admission()
    @console_app_admission(modes=(AppMode.ADVANCED_CHAT,))
    @edit_permission_required
    @rbac_permission_required(_VIEW)
    @model_validate(HumanInputFormPreviewPayload)
    def post(self, args: HumanInputFormPreviewPayload, context: RequestContext, app: AppRequestContext, node_id: str):
        """Preview the form with upstream inputs from this editor."""
        preview = application_services().workflow_debug.form(context, app, node_id, args.inputs)
        return dump_response(HumanInputFormPreviewResponse, preview)


@console_ns.route("/apps/<uuid:app_id>/advanced-chat/workflows/draft/human-input/nodes/<string:node_id>/form/run")
class AdvancedChatDraftHumanInputFormRunApi(Resource):
    @console_ns.doc("submit_advanced_chat_draft_human_input_form")
    @console_ns.doc(description="Submit human input form preview for advanced chat workflow")
    @console_ns.doc(params={"app_id": "Application ID", "node_id": "Node ID"})
    @console_ns.expect(console_ns.models[HumanInputFormPreviewSubmitPayload.__name__])
    @console_ns.response(
        200,
        "Human input form submission result",
        console_ns.models[HumanInputFormSubmitResponse.__name__],
    )
    @console_account_admission()
    @rbac_permission_required(_TEST)
    @console_app_admission(modes=(AppMode.ADVANCED_CHAT,))
    @edit_permission_required
    @model_validate(HumanInputFormPreviewSubmitPayload)
    def post(
        self, args: HumanInputFormPreviewSubmitPayload, context: RequestContext, app: AppRequestContext, node_id: str
    ):
        """Validate the selected action before saving the editor's draft outputs."""
        result = application_services().workflow_debug.form(
            context, app, node_id, args.inputs, FormSubmission(args.action, args.form_inputs)
        )
        return jsonable_encoder(result)


@console_ns.route("/apps/<uuid:app_id>/workflows/draft/human-input/nodes/<string:node_id>/form/preview")
class WorkflowDraftHumanInputFormPreviewApi(Resource):
    @console_ns.doc("get_workflow_draft_human_input_form")
    @console_ns.doc(description="Get human input form preview for workflow")
    @console_ns.doc(params={"app_id": "Application ID", "node_id": "Node ID"})
    @console_ns.expect(console_ns.models[HumanInputFormPreviewPayload.__name__])
    @console_ns.response(200, "Human input form preview", console_ns.models[HumanInputFormPreviewResponse.__name__])
    @console_account_admission()
    @console_app_admission(modes=(AppMode.WORKFLOW,))
    @edit_permission_required
    @rbac_permission_required(_VIEW)
    @model_validate(HumanInputFormPreviewPayload)
    def post(self, args: HumanInputFormPreviewPayload, context: RequestContext, app: AppRequestContext, node_id: str):
        """Preview the form with upstream inputs from this editor."""
        preview = application_services().workflow_debug.form(context, app, node_id, args.inputs)
        return dump_response(HumanInputFormPreviewResponse, preview)


@console_ns.route("/apps/<uuid:app_id>/workflows/draft/human-input/nodes/<string:node_id>/form/run")
class WorkflowDraftHumanInputFormRunApi(Resource):
    @console_ns.doc("submit_workflow_draft_human_input_form")
    @console_ns.doc(description="Submit human input form preview for workflow")
    @console_ns.doc(params={"app_id": "Application ID", "node_id": "Node ID"})
    @console_ns.expect(console_ns.models[HumanInputFormPreviewSubmitPayload.__name__])
    @console_ns.response(
        200,
        "Human input form submission result",
        console_ns.models[HumanInputFormSubmitResponse.__name__],
    )
    @console_account_admission()
    @rbac_permission_required(_TEST)
    @console_app_admission(modes=(AppMode.WORKFLOW,))
    @edit_permission_required
    @model_validate(HumanInputFormPreviewSubmitPayload)
    def post(
        self, args: HumanInputFormPreviewSubmitPayload, context: RequestContext, app: AppRequestContext, node_id: str
    ):
        """Validate the selected action before saving the editor's draft outputs."""
        result = application_services().workflow_debug.form(
            context, app, node_id, args.inputs, FormSubmission(args.action, args.form_inputs)
        )
        return jsonable_encoder(result)


@console_ns.route("/apps/<uuid:app_id>/workflows/draft/human-input/nodes/<string:node_id>/delivery-test")
class WorkflowDraftHumanInputDeliveryTestApi(Resource):
    @console_ns.doc("test_workflow_draft_human_input_delivery")
    @console_ns.doc(description="Test human input delivery for workflow")
    @console_ns.doc(params={"app_id": "Application ID", "node_id": "Node ID"})
    @console_ns.expect(console_ns.models[HumanInputDeliveryTestPayload.__name__])
    @console_ns.response(200, "Human input delivery test result", console_ns.models[EmptyObjectResponse.__name__])
    @console_account_admission()
    @console_app_admission(modes=(AppMode.WORKFLOW, AppMode.ADVANCED_CHAT))
    @edit_permission_required
    @rbac_permission_required(_TEST)
    @model_validate(HumanInputDeliveryTestPayload)
    def post(self, args: HumanInputDeliveryTestPayload, context: RequestContext, app: AppRequestContext, node_id: str):
        """Send the selected delivery method using the admitted editor's inputs."""
        application_services().workflow_debug.form(
            context, app, node_id, args.inputs, DeliveryTest(args.delivery_method_id)
        )
        return {}


@console_ns.route("/apps/<uuid:app_id>/workflows/draft/run")
class DraftWorkflowRunApi(Resource):
    @error_responses(InvokeRateLimitHttpError)
    @console_ns.doc("run_draft_workflow")
    @console_ns.doc(description="Run draft workflow")
    @console_ns.doc(params={"app_id": "Application ID"})
    @console_ns.expect(console_ns.models[DraftWorkflowRunPayload.__name__])
    @console_ns.response(
        200,
        "Draft workflow run started successfully",
        console_ns.models[GeneratedAppResponse.__name__],
    )
    @console_ns.response(403, "Permission denied")
    @console_account_admission()
    @rbac_permission_required(_TEST)
    @edit_permission_required
    @console_app_admission(modes=(AppMode.WORKFLOW,))
    @model_validate(DraftWorkflowRunPayload)
    @test_credential_errors
    def post(self, payload: DraftWorkflowRunPayload, context: RequestContext, app: AppRequestContext):
        """
        Run draft workflow
        """
        args = payload.model_dump(exclude_none=True)

        external_trace_id = get_external_trace_id(request)
        if external_trace_id:
            args["external_trace_id"] = external_trace_id

        try:
            response = application_services().workflow_debug.start(context, app, args, mode=AppMode.WORKFLOW)
            return helper.compact_generate_response(response)
        except InvokeRateLimitError as ex:
            raise InvokeRateLimitHttpError(ex.description) from ex


@console_ns.route("/apps/<uuid:app_id>/workflow-runs/tasks/<string:task_id>/stop")
class WorkflowTaskStopApi(Resource):
    @error_responses(AppNotFoundError)
    @console_ns.doc("stop_workflow_task")
    @console_ns.doc(description="Stop running workflow task")
    @console_ns.doc(params={"app_id": "Application ID", "task_id": "Task ID"})
    @console_ns.response(200, "Task stopped successfully", console_ns.models[SimpleResultResponse.__name__])
    @console_ns.response(404, "Task not found")
    @console_ns.response(403, "Permission denied")
    @console_account_admission()
    @edit_permission_required
    @rbac_permission_required(_TEST)
    def post(self, context: RequestContext, app_id: UUID, task_id: str):
        """Stop the task only for a visible workflow or chatflow."""
        try:
            application_services().workflow_debug.stop(context, str(app_id), task_id)
        except ConsoleAppNotFoundError as error:
            raise AppNotFoundError(str(error)) from error
        return {"result": "success"}


@console_ns.route("/apps/<uuid:app_id>/workflows/draft/nodes/<string:node_id>/run")
class DraftWorkflowNodeRunApi(Resource):
    @console_ns.doc("run_draft_workflow_node")
    @console_ns.doc(description="Run draft workflow node")
    @console_ns.doc(params={"app_id": "Application ID", "node_id": "Node ID"})
    @console_ns.expect(console_ns.models[DraftWorkflowNodeRunPayload.__name__])
    @console_ns.response(
        200,
        "Node run started successfully",
        console_ns.models[WorkflowRunNodeExecutionResponse.__name__],
    )
    @console_ns.response(403, "Permission denied")
    @console_ns.response(404, "Node not found")
    @console_account_admission()
    @rbac_permission_required(_TEST)
    @console_app_admission(modes=_MODES)
    @edit_permission_required
    @model_validate(DraftWorkflowNodeRunPayload)
    @test_credential_errors
    def post(self, payload: DraftWorkflowNodeRunPayload, context: RequestContext, app: AppRequestContext, node_id: str):
        """Execute the admitted node with the validated file mappings and inputs."""
        execution = application_services().workflow_debug.node(
            context, app, node_id, inputs=payload.inputs, query=payload.query, files=payload.files
        )
        return dump_response(WorkflowRunNodeExecutionResponse, execution)


@console_ns.route("/apps/<uuid:app_id>/workflows/draft/nodes/<string:node_id>/last-run")
class DraftWorkflowNodeLastRunApi(Resource):
    @console_ns.doc("get_draft_workflow_node_last_run")
    @console_ns.doc(description="Get last run result for draft workflow node")
    @console_ns.doc(params={"app_id": "Application ID", "node_id": "Node ID"})
    @console_ns.response(
        200,
        "Node last run retrieved successfully",
        console_ns.models[WorkflowRunNodeExecutionResponse.__name__],
    )
    @console_ns.response(404, "Node last run not found")
    @console_ns.response(403, "Permission denied")
    @console_account_admission()
    @rbac_permission_required(_VIEW)
    @console_app_admission(modes=_MODES)
    def get(self, context: RequestContext, app: AppRequestContext, node_id: str):
        """Read the last execution, distinguishing a missing draft from a missing execution."""
        try:
            execution = application_services().workflow_debug.last_run(app, node_id)
        except DebugRunMissingError as error:
            raise NotFound(str(error)) from error
        return dump_response(WorkflowRunNodeExecutionResponse, execution)


@console_ns.route("/apps/<uuid:app_id>/workflows/draft/trigger/run")
class DraftWorkflowTriggerRunApi(Resource):
    """
    Full workflow debug - Polling API for trigger events
    Path: /apps/<uuid:app_id>/workflows/draft/trigger/run
    """

    @error_responses(InvokeRateLimitHttpError)
    @console_ns.doc("poll_draft_workflow_trigger_run")
    @console_ns.doc(description="Poll for trigger events and execute full workflow when event arrives")
    @console_ns.doc(params={"app_id": "Application ID"})
    @console_ns.expect(console_ns.models[DraftWorkflowTriggerRunPayload.__name__])
    @console_ns.response(
        200,
        "Trigger event received and workflow executed successfully",
        console_ns.models[GeneratedAppResponse.__name__],
    )
    @console_ns.response(400, "Trigger run failed", console_ns.models[WorkflowTriggerRunErrorResponse.__name__])
    @console_ns.response(403, "Permission denied")
    @console_ns.response(500, "Internal server error")
    @console_account_admission()
    @rbac_permission_required(_TEST)
    @edit_permission_required
    @console_app_admission(modes=(AppMode.WORKFLOW,))
    @model_validate(DraftWorkflowTriggerRunPayload)
    def post(self, args: DraftWorkflowTriggerRunPayload, context: RequestContext, app: AppRequestContext):
        """Wait for a matching event or start generation at the first ready trigger."""
        return _trigger_response(lambda: application_services().workflow_debug.trigger(context, app, args.node_id))


@console_ns.route("/apps/<uuid:app_id>/workflows/draft/nodes/<string:node_id>/trigger/run")
class DraftWorkflowTriggerNodeApi(Resource):
    """
    Single node debug - Polling API for trigger events
    Path: /apps/<uuid:app_id>/workflows/draft/nodes/<string:node_id>/trigger/run
    """

    @console_ns.doc("poll_draft_workflow_trigger_node")
    @console_ns.doc(description="Poll for trigger events and execute single node when event arrives")
    @console_ns.doc(params={"app_id": "Application ID", "node_id": "Node ID"})
    @console_ns.response(
        200,
        "Trigger event received and node executed successfully",
        console_ns.models[GeneratedAppResponse.__name__],
    )
    @console_ns.response(400, "Trigger run failed", console_ns.models[WorkflowTriggerRunErrorResponse.__name__])
    @console_ns.response(403, "Permission denied")
    @console_ns.response(500, "Internal server error")
    @console_account_admission()
    @rbac_permission_required(_TEST)
    @console_app_admission(modes=(AppMode.WORKFLOW,))
    @edit_permission_required
    def post(self, context: RequestContext, app: AppRequestContext, node_id: str):
        """Return the trigger node execution or a polling response."""
        return _trigger_response(
            lambda: application_services().workflow_debug.trigger_node(context, app, node_id), node_only=True
        )


@console_ns.route("/apps/<uuid:app_id>/workflows/draft/trigger/run-all")
class DraftWorkflowTriggerRunAllApi(Resource):
    """
    Full workflow debug - Polling API for trigger events
    Path: /apps/<uuid:app_id>/workflows/draft/trigger/run-all
    """

    @error_responses(InvokeRateLimitHttpError)
    @console_ns.doc("draft_workflow_trigger_run_all")
    @console_ns.doc(description="Full workflow debug when the start node is a trigger")
    @console_ns.doc(params={"app_id": "Application ID"})
    @console_ns.expect(console_ns.models[DraftWorkflowTriggerRunAllPayload.__name__])
    @console_ns.response(200, "Workflow executed successfully", console_ns.models[GeneratedAppResponse.__name__])
    @console_ns.response(400, "Trigger run failed", console_ns.models[WorkflowTriggerRunErrorResponse.__name__])
    @console_ns.response(403, "Permission denied")
    @console_ns.response(500, "Internal server error")
    @console_account_admission()
    @edit_permission_required
    @rbac_permission_required(_TEST)
    @console_app_admission(modes=(AppMode.WORKFLOW,))
    @model_validate(DraftWorkflowTriggerRunAllPayload)
    def post(self, args: DraftWorkflowTriggerRunAllPayload, context: RequestContext, app: AppRequestContext):
        """Wait for a matching event or start generation at the first ready trigger."""
        return _trigger_response(lambda: application_services().workflow_debug.trigger(context, app, args.node_ids))
