"""Workspace-scoped prompt, code and workflow generation for the Console editor."""

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Protocol, TypedDict

from machinery.context import RequestContext
from runtime_contracts.instructions import (
    InstructionGeneratePayload,
    InstructionHistory,
    ModelConfig,
    RuleCodeGeneratePayload,
    RuleGeneratePayload,
    RuleStructuredOutputPayload,
)
from runtime_contracts.workflow_generation import (
    WorkflowGenerateErrorCode,
    WorkflowGenerateResultDict,
    WorkflowGenerationMode,
    WorkflowGenerationModeRequest,
    WorkflowGraphMode,
)


class InstructionTargetMissingError(Exception):
    """The editor could not locate the requested new instruction target."""


class InvalidInstructionError(Exception):
    def __init__(self, code: WorkflowGenerateErrorCode, message: str, detail: str):
        """Retain separate summary and detail text for the editor's rejection envelope."""
        super().__init__(message)
        self.code = code
        self.detail = detail


class InstructionInputs(Protocol):
    def recent_knowledge_names(self, tenant_id: str, limit: int) -> list[str]: ...
    def draft_node_type(self, tenant_id: str, app_id: str, node_id: str) -> str: ...
    def history(self, tenant_id: str, app_id: str, node_id: str) -> InstructionHistory: ...


class InstructionModels(Protocol):
    def default_code(self, language: str) -> str: ...
    def generate_rule_config(
        self, tenant_id: str, args: RuleGeneratePayload, *, app_id: str | None = None
    ) -> Mapping[str, Any]: ...
    def generate_code(
        self, tenant_id: str, args: RuleCodeGeneratePayload, *, app_id: str | None = None
    ) -> Mapping[str, Any]: ...
    def generate_structured_output(self, tenant_id: str, args: RuleStructuredOutputPayload) -> Mapping[str, Any]: ...
    def modify_instruction(
        self,
        *,
        tenant_id: str,
        app_id: str,
        model_config: ModelConfig,
        last_run: dict[str, Any] | None,
        current: str,
        error_message: str | None,
        instruction: str,
        node_type: str,
        ideal_output: str,
    ) -> Mapping[str, Any]: ...
    def improve_workflow_instruction(
        self, tenant_id: str, *, instruction: str, mode: WorkflowGraphMode, language: str | None
    ) -> str: ...
    def generate_workflow_instruction_suggestions(
        self,
        tenant_id: str,
        *,
        mode: WorkflowGenerationMode,
        language: str | None,
        count: int,
        knowledge_names: Callable[[str, int], list[str]],
    ) -> list[str]: ...


class WorkflowOptions(TypedDict):
    mode: WorkflowGenerationModeRequest
    instruction: str
    ideal_output: str
    model_config: ModelConfig
    current_graph: dict[str, Any] | None


class GraphGenerator(Protocol):
    def generate_workflow_graph(
        self,
        *,
        tenant_id: str,
        mode: WorkflowGenerationModeRequest,
        instruction: str,
        ideal_output: str,
        model_config: ModelConfig,
        current_graph: dict[str, Any] | None,
    ) -> WorkflowGenerateResultDict: ...
    def generate_workflow_graph_stream(
        self,
        *,
        tenant_id: str,
        mode: WorkflowGenerationModeRequest,
        instruction: str,
        ideal_output: str,
        model_config: ModelConfig,
        current_graph: dict[str, Any] | None,
    ) -> Iterator[tuple[str, dict[str, Any]]]: ...


# Upper bound for the generator's free-text inputs. Generous for prose (a
# detailed instruction rarely passes 2k chars) while keeping the
# planner+builder prompts well inside every mainstream context window.
# Mirrored by the ``maxLength`` on the frontend generator textarea.
_MAX_INSTRUCTION_LENGTH = 10_000


def _validate_instruction(instruction: str, ideal_output: str | None) -> None:
    """Reject blank or overlong text before any model call. Improvement has no ideal-output field."""
    if not instruction.strip():
        raise InvalidInstructionError(
            WorkflowGenerateErrorCode.EMPTY_INSTRUCTION, "Instruction is required", "Instruction is required"
        )
    if len(instruction) > _MAX_INSTRUCTION_LENGTH or len(ideal_output or "") > _MAX_INSTRUCTION_LENGTH:
        prefix = "Instruction must" if ideal_output is None else "Instruction and ideal output must each"
        raise InvalidInstructionError(
            WorkflowGenerateErrorCode.INSTRUCTION_TOO_LONG,
            "Instruction is too long",
            f"{prefix} be at most {_MAX_INSTRUCTION_LENGTH} characters",
        )


@dataclass(frozen=True, slots=True)
class ConsoleInstructions:
    inputs: InstructionInputs
    models: InstructionModels
    graphs: GraphGenerator
    prompt_template: str
    code_template: str

    def template(self, kind: str) -> str:
        """Return the requested static editor template, rejecting unrecognized names."""
        if kind == "prompt":
            return self.prompt_template
        if kind == "code":
            return self.code_template
        raise ValueError(f"Invalid type: {kind}")

    def rule(
        self, context: RequestContext, args: RuleGeneratePayload | RuleStructuredOutputPayload
    ) -> Mapping[str, Any]:
        """Generate the validated rule variant under the caller's active workspace."""
        tenant_id = context.active_workspace_id
        if isinstance(args, RuleCodeGeneratePayload):
            return self.models.generate_code(tenant_id=tenant_id, args=args)
        if isinstance(args, RuleStructuredOutputPayload):
            return self.models.generate_structured_output(tenant_id=tenant_id, args=args)
        return self.models.generate_rule_config(tenant_id=tenant_id, args=args)

    def instruction(self, context: RequestContext, args: InstructionGeneratePayload) -> Mapping[str, Any]:
        """Create instructions for untouched nodes or edit existing text with detached execution history.

        Missing create targets reject the request. Unsupported node types retain their successful error envelope.
        """
        tenant_id = context.active_workspace_id
        if args.node_id and args.current in (self.models.default_code(args.language), ""):
            node_type = self.inputs.draft_node_type(tenant_id, args.flow_id, args.node_id)
            if node_type in {"llm", "agent"}:
                return self.models.generate_rule_config(
                    tenant_id=tenant_id,
                    app_id=args.flow_id,
                    args=RuleGeneratePayload(
                        instruction=args.instruction, model_config=args.model_config_data, no_variable=True
                    ),
                )
            if node_type == "code":
                return self.models.generate_code(
                    tenant_id=tenant_id,
                    app_id=args.flow_id,
                    args=RuleCodeGeneratePayload(
                        instruction=args.instruction, model_config=args.model_config_data, code_language=args.language
                    ),
                )
            return {"error": f"invalid node type: {node_type}"}
        if not args.current:
            raise InstructionTargetMissingError("incompatible parameters")
        history = self.inputs.history(tenant_id, args.flow_id, args.node_id)
        return self.models.modify_instruction(
            tenant_id=tenant_id,
            app_id=args.flow_id,
            model_config=args.model_config_data,
            last_run=history.last_run,
            current=args.current,
            error_message=history.error,
            instruction=args.instruction,
            node_type=history.node_type,
            ideal_output=args.ideal_output,
        )

    def suggestions(
        self, context: RequestContext, *, mode: WorkflowGenerationMode, language: str | None, count: int
    ) -> list[str]:
        """Return model suggestions, allowing an empty list when the default model is unavailable."""
        return self.models.generate_workflow_instruction_suggestions(
            tenant_id=context.active_workspace_id,
            mode=mode,
            language=language,
            count=count,
            knowledge_names=self.inputs.recent_knowledge_names,
        )

    def improve(
        self, context: RequestContext, *, instruction: str, mode: WorkflowGraphMode, language: str | None
    ) -> tuple[str, bool]:
        """Return the trimmed original when the model cannot improve valid editor text."""
        _validate_instruction(instruction, None)
        original = instruction.strip()
        improved = self.models.improve_workflow_instruction(
            tenant_id=context.active_workspace_id, instruction=original, mode=mode, language=language
        )
        return improved or original, bool(improved)

    def workflow(self, context: RequestContext, options: WorkflowOptions) -> WorkflowGenerateResultDict:
        """Validate editor text before blocking graph generation in the active workspace."""
        _validate_instruction(options["instruction"], options["ideal_output"])
        return self.graphs.generate_workflow_graph(tenant_id=context.active_workspace_id, **options)

    def workflow_stream(
        self, context: RequestContext, options: WorkflowOptions
    ) -> Iterator[tuple[str, dict[str, Any]]]:
        """Reject invalid instructions synchronously and invoke the planner only as the stream is read."""
        _validate_instruction(options["instruction"], options["ideal_output"])

        def events() -> Iterator[tuple[str, dict[str, Any]]]:
            yield from self.graphs.generate_workflow_graph_stream(tenant_id=context.active_workspace_id, **options)

        return events()
