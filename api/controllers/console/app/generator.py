import json
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any, Literal

from flask_restx import Resource
from pydantic import BaseModel, ConfigDict, Field, RootModel

from controllers.common.fields import ErrorMessageResponse, SimpleDataResponse
from controllers.common.schema import register_enum_models, register_response_schema_models, register_schema_models
from controllers.console import console_ns
from controllers.console.app.error import (
    CompletionRequestError,
    ProviderModelCurrentlyNotSupportError,
    ProviderNotInitializeError,
    ProviderQuotaExceededError,
)
from controllers.console.flask_admission import console_account_admission
from controllers.console.wraps import model_validate
from domain.model_runtime.errors import ModelCurrentlyNotSupportError, ProviderTokenNotInitError, QuotaExceededError
from extensions.ext_application_services import application_services
from fields.base import ResponseModel
from graphon.model_runtime.entities.llm_entities import LLMMode
from graphon.model_runtime.errors.invoke import InvokeError
from libs.external_api import error_responses
from libs.helper import compact_generate_response, dump_response
from machinery.context import RequestContext
from runtime_contracts.instructions import (
    InstructionGeneratePayload,
    ModelConfig,
    RuleCodeGeneratePayload,
    RuleGeneratePayload,
    RuleStructuredOutputPayload,
)
from runtime_contracts.workflow_generation import WorkflowGenerateErrorCode, WorkflowGraphMode
from services.app.instructions import InstructionTargetMissingError, InvalidInstructionError, WorkflowOptions


class InstructionTemplatePayload(BaseModel):
    type: str = Field(..., description="Instruction template type")


class WorkflowGraphPosition(BaseModel):
    x: float
    y: float


class WorkflowGraphViewport(WorkflowGraphPosition):
    zoom: float


class WorkflowGraphNode(BaseModel):
    """React Flow node shape accepted and returned by the generator.

    Node-specific configuration lives under ``data`` and wrapper metadata
    differs for container children, so unknown wrapper fields must survive
    request validation and response serialization.
    """

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    id: str
    type: str
    position: WorkflowGraphPosition
    data: dict[str, Any]


class WorkflowGraphEdge(BaseModel):
    """React Flow edge shape with extensible renderer metadata."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    id: str
    source: str
    target: str
    type: str


class WorkflowGraph(BaseModel):
    nodes: list[WorkflowGraphNode]
    edges: list[WorkflowGraphEdge]
    viewport: WorkflowGraphViewport


class WorkflowGeneratePayload(BaseModel):
    """Payload for the cmd+k `/create` and `/refine` workflow generator endpoint.

    See ``services/workflow_generator_service.py`` for behaviour. Errors are
    surfaced through the same envelope as ``/rule-generate`` so the frontend
    can reuse its existing handler.
    """

    mode: Literal["workflow", "advanced-chat", "auto"] = Field(
        ...,
        description="Target app mode for the generated graph; 'auto' lets the backend classify the instruction",
    )
    instruction: str = Field(..., description="Natural-language workflow description")
    ideal_output: str = Field(default="", description="Optional sample output for grounding")
    model_config_data: ModelConfig = Field(
        ...,
        alias="model_config",
        description="Model configuration",
    )
    current_graph: WorkflowGraph | None = Field(
        default=None,
        description="Existing draft graph to refine (cmd+k `/refine`); omit for create-from-scratch",
    )


class WorkflowInstructionSuggestionsPayload(BaseModel):
    """Payload for the workflow-generator instruction-suggestions endpoint.

    Runs before the user picks a model, so the suggestions come from the
    tenant's default model. The underlying generator never raises — an empty
    ``suggestions`` list is a valid 200 (soft-fail).
    """

    mode: Literal["workflow", "advanced-chat"] = Field(..., description="Target app mode for the suggestions")
    language: str | None = Field(default=None, description="Optional language to write the suggestions in")
    count: int = Field(default=4, ge=1, le=6, description="Number of suggestions to return (1-6)")


class WorkflowInstructionImprovePayload(BaseModel):
    """Payload for the workflow-generator instruction-improvement endpoint.

    Backs the composer's "Add missing details" action. It runs before an app
    exists and before the user picks a model, so the rewrite comes from the
    tenant's default model. The underlying generator never raises -- the
    original text with ``changed: false`` is a valid 200 (soft-fail).
    """

    instruction: str = Field(..., description="The build instruction to expand")
    mode: WorkflowGraphMode = Field(
        default=WorkflowGraphMode.WORKFLOW, description="Target app mode the instruction is written for"
    )
    language: str | None = Field(default=None, description="Optional language to write the rewrite in")


class WorkflowGenerateErrorResponse(ResponseModel):
    code: WorkflowGenerateErrorCode
    detail: str
    node_id: str | None = None


class WorkflowGenerateRejectedResponse(ResponseModel):
    """400 body when the boundary guard rejects the instruction before generating."""

    error: str
    errors: list[WorkflowGenerateErrorResponse]


class WorkflowGenerateResponse(ResponseModel):
    graph: WorkflowGraph
    message: str = ""
    app_name: str = ""
    icon: str = ""
    error: str = ""
    errors: list[WorkflowGenerateErrorResponse] = Field(default_factory=list)
    mode: Literal["workflow", "advanced-chat"] | None = None


class WorkflowPlanNodeResponse(ResponseModel):
    label: str
    node_type: str
    purpose: str = ""


class WorkflowPlanStartInputResponse(ResponseModel):
    variable: str
    label: str = ""
    type: str = ""


class WorkflowGeneratePlanEventResponse(ResponseModel):
    event: Literal["plan"] = "plan"
    title: str = ""
    description: str = ""
    app_name: str = ""
    icon: str = ""
    mode: WorkflowGraphMode
    nodes: list[WorkflowPlanNodeResponse]
    start_inputs: list[WorkflowPlanStartInputResponse] = Field(default_factory=list)


class WorkflowGenerateResultEventResponse(WorkflowGenerateResponse):
    event: Literal["result"] = "result"


class WorkflowGenerateStreamEventResponse(
    RootModel[WorkflowGeneratePlanEventResponse | WorkflowGenerateResultEventResponse]
):
    """Schema for each JSON object carried by an SSE ``data:`` frame."""


class WorkflowInstructionSuggestionsResponse(ResponseModel):
    suggestions: list[str]


class WorkflowInstructionImproveResponse(ResponseModel):
    """``instruction`` is always usable: the rewrite, or the caller's own text.

    ``changed`` is what distinguishes the two, so a client can tell an
    improvement from a soft failure without diffing the strings itself.
    """

    instruction: str
    changed: bool


class GeneratorResponse(RootModel[Any]):
    root: Any


class RuleGenerateResponse(ResponseModel):
    prompt: str
    variables: list[str]
    opening_statement: str
    error: str


class StructuredOutputGenerateResponse(ResponseModel):
    output: str = Field(description="Generated JSON Schema, empty when generation failed")
    error: str = Field(description="Failure reason, empty on success")


register_enum_models(console_ns, LLMMode)
register_schema_models(
    console_ns,
    RuleGeneratePayload,
    RuleCodeGeneratePayload,
    RuleStructuredOutputPayload,
    InstructionGeneratePayload,
    InstructionTemplatePayload,
    WorkflowGeneratePayload,
    WorkflowInstructionSuggestionsPayload,
    WorkflowInstructionImprovePayload,
    ModelConfig,
)
register_response_schema_models(
    console_ns,
    GeneratorResponse,
    RuleGenerateResponse,
    StructuredOutputGenerateResponse,
    SimpleDataResponse,
    WorkflowGenerateResponse,
    WorkflowGenerateRejectedResponse,
    ErrorMessageResponse,
    WorkflowGeneratePlanEventResponse,
    WorkflowGenerateResultEventResponse,
    WorkflowGenerateStreamEventResponse,
    WorkflowInstructionSuggestionsResponse,
    WorkflowInstructionImproveResponse,
)


@contextmanager
def _model_errors() -> Generator[None]:
    """Map provider failures before the HTTP response begins."""
    try:
        yield
    except ProviderTokenNotInitError as ex:
        raise ProviderNotInitializeError(ex.description) from ex
    except QuotaExceededError as caught_error:
        raise ProviderQuotaExceededError() from caught_error
    except ModelCurrentlyNotSupportError as caught_error:
        raise ProviderModelCurrentlyNotSupportError() from caught_error
    except InvokeError as e:
        raise CompletionRequestError(e.description) from e


def _rejection(error: InvalidInstructionError) -> tuple[dict[str, Any], int]:
    """Keep validation errors free of optional node metadata absent from the request."""
    return {"error": str(error), "errors": [{"code": error.code, "detail": error.detail}]}, 400


def _workflow_options(payload: WorkflowGeneratePayload) -> WorkflowOptions:
    """Preserve graph extensions and exclude omitted fields when passing editor inputs to generation."""
    return WorkflowOptions(
        mode=payload.mode,
        instruction=payload.instruction,
        model_config=payload.model_config_data,
        ideal_output=payload.ideal_output,
        current_graph=payload.current_graph.model_dump(by_alias=True, exclude_none=True)
        if payload.current_graph
        else None,
    )


@console_ns.route("/rule-generate")
class RuleGenerateApi(Resource):
    @error_responses(
        CompletionRequestError,
        ProviderModelCurrentlyNotSupportError,
        ProviderNotInitializeError,
        ProviderQuotaExceededError,
    )
    @console_ns.doc("generate_rule_config")
    @console_ns.doc(description="Generate rule configuration using LLM")
    @console_ns.expect(console_ns.models[RuleGeneratePayload.__name__])
    @console_ns.response(
        200,
        "Rule configuration generated successfully",
        console_ns.models[RuleGenerateResponse.__name__],
    )
    @console_ns.response(400, "Invalid request parameters")
    @console_account_admission()
    @model_validate(RuleGeneratePayload)
    def post(self, req_data: RuleGeneratePayload, context: RequestContext):
        """Generate a prompt for the admitted workspace and validate its response fields."""
        with _model_errors():
            rules = application_services().instructions.rule(context, req_data)
        return dump_response(RuleGenerateResponse, rules)


@console_ns.route("/rule-code-generate")
class RuleCodeGenerateApi(Resource):
    @error_responses(
        CompletionRequestError,
        ProviderModelCurrentlyNotSupportError,
        ProviderNotInitializeError,
        ProviderQuotaExceededError,
    )
    @console_ns.doc("generate_rule_code")
    @console_ns.doc(description="Generate code rules using LLM")
    @console_ns.expect(console_ns.models[RuleCodeGeneratePayload.__name__])
    @console_ns.response(200, "Code rules generated successfully", console_ns.models[GeneratorResponse.__name__])
    @console_ns.response(400, "Invalid request parameters")
    @console_account_admission()
    @model_validate(RuleCodeGeneratePayload)
    def post(self, req_data: RuleCodeGeneratePayload, context: RequestContext):
        """Return the generated rule or the Console provider error."""
        with _model_errors():
            return application_services().instructions.rule(context, req_data)


@console_ns.route("/rule-structured-output-generate")
class RuleStructuredOutputGenerateApi(Resource):
    @error_responses(
        CompletionRequestError,
        ProviderModelCurrentlyNotSupportError,
        ProviderNotInitializeError,
        ProviderQuotaExceededError,
    )
    @console_ns.doc("generate_structured_output")
    @console_ns.doc(description="Generate structured output rules using LLM")
    @console_ns.expect(console_ns.models[RuleStructuredOutputPayload.__name__])
    @console_ns.response(
        200,
        "Structured output generated successfully",
        console_ns.models[StructuredOutputGenerateResponse.__name__],
    )
    @console_ns.response(400, "Invalid request parameters")
    @console_account_admission()
    @model_validate(RuleStructuredOutputPayload)
    def post(self, req_data: RuleStructuredOutputPayload, context: RequestContext):
        """Return the generated rule or the Console provider error."""
        with _model_errors():
            return application_services().instructions.rule(context, req_data)


@console_ns.route("/instruction-generate")
class InstructionGenerateApi(Resource):
    @error_responses(
        CompletionRequestError,
        ProviderModelCurrentlyNotSupportError,
        ProviderNotInitializeError,
        ProviderQuotaExceededError,
    )
    @console_ns.doc("generate_instruction")
    @console_ns.doc(description="Generate instruction for workflow nodes or general use")
    @console_ns.expect(console_ns.models[InstructionGeneratePayload.__name__])
    @console_ns.response(200, "Instruction generated successfully", console_ns.models[GeneratorResponse.__name__])
    @console_ns.response(
        400,
        "Invalid request parameters or flow/workflow not found",
        console_ns.models[ErrorMessageResponse.__name__],
    )
    @console_account_admission()
    @model_validate(InstructionGeneratePayload)
    def post(self, req_data: InstructionGeneratePayload, context: RequestContext):
        """Generate editor instructions and preserve target lookup errors as HTTP 400."""
        with _model_errors():
            try:
                return application_services().instructions.instruction(context, req_data)
            except InstructionTargetMissingError as exc:
                return {"error": str(exc)}, 400


@console_ns.route("/instruction-generate/template")
class InstructionGenerationTemplateApi(Resource):
    @console_ns.doc("get_instruction_template")
    @console_ns.doc(description="Get instruction generation template")
    @console_ns.expect(console_ns.models[InstructionTemplatePayload.__name__])
    @console_ns.response(200, "Template retrieved successfully", console_ns.models[SimpleDataResponse.__name__])
    @console_ns.response(400, "Invalid request parameters")
    @console_account_admission()
    @model_validate(InstructionTemplatePayload)
    def post(self, req_data: InstructionTemplatePayload, context: RequestContext):
        """Return the requested template to the admitted member."""
        return {"data": application_services().instructions.template(req_data.type)}


@console_ns.route("/workflow-generate")
class WorkflowGenerateApi(Resource):
    """Generate a Workflow / Chatflow draft graph from a natural-language description.

    Triggered by the cmd+k `/create` slash command. Returns a graph payload
    shaped exactly like ``WorkflowService.sync_draft_workflow``'s input, so the
    frontend can hand it straight to ``/apps/{id}/workflows/draft``.
    """

    @error_responses(
        CompletionRequestError,
        ProviderModelCurrentlyNotSupportError,
        ProviderNotInitializeError,
        ProviderQuotaExceededError,
    )
    @console_ns.doc("generate_workflow_graph")
    @console_ns.doc(description="Generate a Dify workflow graph from natural language")
    @console_ns.expect(console_ns.models[WorkflowGeneratePayload.__name__])
    @console_ns.response(
        200,
        "Workflow graph generated successfully",
        console_ns.models[WorkflowGenerateResponse.__name__],
    )
    @console_ns.response(
        400, "Invalid request parameters", console_ns.models[WorkflowGenerateRejectedResponse.__name__]
    )
    @console_account_admission()
    @model_validate(WorkflowGeneratePayload)
    def post(self, req_data: WorkflowGeneratePayload, context: RequestContext):
        """Serialize a blocking result or return the editor's validation envelope."""
        with _model_errors():
            try:
                result = application_services().instructions.workflow(context, _workflow_options(req_data))
            except InvalidInstructionError as exc:
                return _rejection(exc)
        return dump_response(WorkflowGenerateResponse, result)


@console_ns.route("/workflow-generate/suggestions")
class WorkflowInstructionSuggestionsApi(Resource):
    """Suggest short, buildable example instructions for the cmd+k generator.

    Runs before a model is selected (uses the tenant's default model). The
    underlying generator never raises, so an empty list is a valid 200 — the
    frontend renders "no suggestions" rather than an error, so no provider-error
    mapping is needed here.
    """

    @console_ns.doc("generate_workflow_instruction_suggestions")
    @console_ns.doc(description="Suggest example workflow-generator instructions for the tenant")
    @console_ns.expect(console_ns.models[WorkflowInstructionSuggestionsPayload.__name__])
    @console_ns.response(
        200,
        "Suggestions generated successfully",
        console_ns.models[WorkflowInstructionSuggestionsResponse.__name__],
    )
    @console_ns.response(400, "Invalid request parameters")
    @console_account_admission()
    @model_validate(WorkflowInstructionSuggestionsPayload)
    def post(self, req_data: WorkflowInstructionSuggestionsPayload, context: RequestContext):
        """An empty suggestions list is a valid response."""
        suggestions = application_services().instructions.suggestions(
            context, mode=req_data.mode, language=req_data.language, count=req_data.count
        )
        return dump_response(WorkflowInstructionSuggestionsResponse, {"suggestions": suggestions})


@console_ns.route("/workflow-generate/improve")
class WorkflowInstructionImproveApi(Resource):
    """Expand a build instruction with the details it leaves unstated.

    Backs the composer's "Add missing details" action. Runs before an app exists
    and before a model is selected, so it is tenant-scoped and uses the tenant's
    default model. The underlying generator never raises: when it cannot improve
    the text this returns the caller's own instruction with ``changed: false``
    rather than an error, so the action can never strand what the user typed.
    """

    @console_ns.doc("improve_workflow_instruction")
    @console_ns.doc(description="Expand a workflow-generator instruction with the details it leaves unstated")
    @console_ns.expect(console_ns.models[WorkflowInstructionImprovePayload.__name__])
    @console_ns.response(
        200,
        "Instruction returned successfully",
        console_ns.models[WorkflowInstructionImproveResponse.__name__],
    )
    @console_ns.response(400, "Invalid request parameters")
    @console_account_admission()
    @model_validate(WorkflowInstructionImprovePayload)
    def post(self, req_data: WorkflowInstructionImprovePayload, context: RequestContext):
        """Serialize the model rewrite or its unchanged fallback, preserving validation failures."""
        try:
            instruction, changed = application_services().instructions.improve(
                context, instruction=req_data.instruction, mode=req_data.mode, language=req_data.language
            )
        except InvalidInstructionError as exc:
            return _rejection(exc)
        return dump_response(WorkflowInstructionImproveResponse, {"instruction": instruction, "changed": changed})


@console_ns.route("/workflow-generate/stream")
class WorkflowGenerateStreamApi(Resource):
    """Plan-first streaming variant of ``/workflow-generate`` (Server-Sent Events).

    Emits a ``plan`` event (high-level node list + app metadata) as soon as the
    planner returns, then a final ``result`` event with the full graph — the
    SAME envelope ``/workflow-generate`` returns. Provider-init / invoke errors
    are surfaced as a single ``result`` event (code ``MODEL_ERROR``) so the
    frontend's stream parser always receives a result rather than a non-SSE HTTP
    error.
    """

    @console_ns.doc("generate_workflow_graph_stream")
    @console_ns.doc(description="Stream a Dify workflow graph (plan then result) via SSE")
    @console_ns.expect(console_ns.models[WorkflowGeneratePayload.__name__])
    @console_ns.response(
        200,
        "Server-Sent Events stream; each data frame matches this plan/result event schema",
        console_ns.models[WorkflowGenerateStreamEventResponse.__name__],
    )
    @console_ns.response(
        400, "Invalid request parameters", console_ns.models[WorkflowGenerateRejectedResponse.__name__]
    )
    @console_account_admission()
    @model_validate(WorkflowGeneratePayload)
    def post(self, req_data: WorkflowGeneratePayload, context: RequestContext):
        """Reject invalid input before SSE, then serialize the plan, result or terminal provider failure."""
        try:
            events = application_services().instructions.workflow_stream(context, _workflow_options(req_data))
        except InvalidInstructionError as exc:
            return _rejection(exc)

        def generate() -> Generator[str]:
            """Frame each event once and release the planner on disconnect or serialization failure."""
            try:
                for event_name, payload in events:
                    body = {"event": event_name, **payload}
                    if event_name == "plan":
                        plan_event = WorkflowGeneratePlanEventResponse.model_validate(body)
                        yield f"data: {json.dumps(plan_event.model_dump(mode='json'))}\n\n"
                    else:
                        result_event = WorkflowGenerateResultEventResponse.model_validate(body)
                        yield f"data: {json.dumps(result_event.model_dump(mode='json'))}\n\n"
            except (ProviderTokenNotInitError, QuotaExceededError, ModelCurrentlyNotSupportError, InvokeError) as e:
                # The model instance is resolved inside the service (lazily, on
                # first iteration), so a provider / init error surfaces here.
                # Emit it as a single SSE result event rather than a non-SSE
                # error response so the frontend's stream parser always gets a
                # result it can render.
                detail = getattr(e, "description", None) or str(e) or "Model invocation failed"
                error_body = {
                    "event": "result",
                    "graph": {"nodes": [], "edges": [], "viewport": {"x": 0.0, "y": 0.0, "zoom": 0.7}},
                    "error": detail,
                    "errors": [{"code": WorkflowGenerateErrorCode.MODEL_ERROR, "detail": detail}],
                }
                error_event = WorkflowGenerateResultEventResponse.model_validate(error_body)
                yield f"data: {json.dumps(error_event.model_dump(mode='json'))}\n\n"

            finally:
                if hasattr(events, "close"):
                    events.close()

        return compact_generate_response(generate())
