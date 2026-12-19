"""Console debugger message preparation, build finalization and owner-scoped cancellation."""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Protocol, cast

from enums.agent import AgentConfigDraftType
from enums.app import AppMode
from enums.creator import CreatorUserRole
from machinery.context import AppRequestContext, RequestContext
from runtime_contracts.generation import InvokeFrom
from services.app.console_admission import ConsoleAppAdmission
from services.errors.app import ConsoleAppNotFoundError

CHAT_MODES = (AppMode.CHAT, AppMode.AGENT_CHAT, AppMode.AGENT)
COMPLETION_MODES = (AppMode.COMPLETION,)
type DebugOutput = Mapping[str, object] | Iterable[str]


class AgentConsoleConversationMissingError(Exception):
    """The supplied conversation does not identify the account's selected debug session."""


class AgentConsolePreviewDisabledError(Exception):
    """The deployment does not allow Agent preview runs."""


class AgentConsoleBlockingUnsupportedError(Exception):
    """Agent App generation does not support explicitly requested blocking responses."""


BUILD_CHAT_FINALIZATION_QUERY = """Finalize this Build chat configuration for the agent.

This step is only for persisting Agent config changes discovered in the current Build chat. Do not install packages,
edit workspace files, run validation or debugging commands, make exploratory checks, or perform other work.

Use only the current Build chat message history to identify changes that need to be persisted. Do not inspect, test, or
validate old config unless the message history already shows that the old config is invalid.

Only update the build-draft config note when the current Build chat contains durable context that later runs need.
Write the config note in the language used by the message history.
Do not create, update, delete, inspect, or fill gaps in other Agent config resources, including config files, config
skills, config env, tools, models, knowledge, or prompt settings.

When updating the config note with the Agent config CLI usage provided in the runtime prompt, record only durable
context needed by later runs, such as:

- what you installed or configured outside the workspace for this agent,
- where those external updates live, including CLI tools, packages, and persistent $HOME paths,
- how the agent should use it in later runs,
- any setup, authentication, or user action still required.

After config persistence completes, respond FINISHED."""


@dataclass(frozen=True, slots=True)
class DebugResponse:
    output: DebugOutput
    preflight_agent_stream: bool


class DebugRuntime(Protocol):
    def generate_for_app(
        self,
        context: RequestContext,
        app_id: str,
        *,
        modes: tuple[AppMode, ...],
        args: Mapping[str, object],
        blocking_requested: bool,
    ) -> DebugResponse: ...
    def generate_chat(
        self,
        context: RequestContext,
        agent_id: str,
        *,
        args: Mapping[str, object],
        draft_type: AgentConfigDraftType,
        conversation_id: str | None,
    ) -> DebugOutput: ...


class DebugTasks(Protocol):
    def stop_task(self, task_id: str, invoke_from: InvokeFrom, user_id: str) -> bool: ...
    def stop_workflow_task(
        self, *, tenant_id: str, app_id: str, task_id: str, app_mode: AppMode, owner: tuple[CreatorUserRole, str]
    ) -> bool: ...


@dataclass(frozen=True, slots=True)
class ConsoleGeneration:
    admission: ConsoleAppAdmission
    runtime: DebugRuntime
    tasks: DebugTasks
    resolve_agent: Callable[[RequestContext, str], str]

    def generate(
        self,
        context: RequestContext,
        app: AppRequestContext,
        *,
        args: Mapping[str, object],
        modes: tuple[AppMode, ...],
        blocking_requested: bool,
    ) -> DebugResponse:
        """Run an admitted debug request without auto-naming, rejecting foreign scopes before dispatch."""
        if context.active_workspace_id != app.tenant_id:
            raise ConsoleAppNotFoundError("App not found.")
        return self.runtime.generate_for_app(
            context,
            app.app_id,
            modes=modes,
            args={**args, "auto_generate_name": False},
            blocking_requested=blocking_requested,
        )

    def agent_chat(
        self, context: RequestContext, agent_id: str, *, args: Mapping[str, object], blocking_requested: bool
    ) -> DebugOutput:
        """Direct Agent routes reject explicit blocking before resolving the requested conversation."""
        if blocking_requested:
            raise AgentConsoleBlockingUnsupportedError
        return self.runtime.generate_chat(
            context,
            agent_id,
            args={**args, "response_mode": "streaming", "auto_generate_name": False},
            draft_type=AgentConfigDraftType(args["draft_type"]),
            conversation_id=cast(str | None, args.get("conversation_id")),
        )

    def finalize(self, context: RequestContext, agent_id: str, trace_id: str | None) -> DebugOutput:
        """Start one build-draft turn for the caller. The transport must drain it to message_end."""
        args: dict[str, object] = {
            "query": BUILD_CHAT_FINALIZATION_QUERY,
            "inputs": {},
            "draft_type": AgentConfigDraftType.DEBUG_BUILD.value,
        }
        if trace_id:
            args["external_trace_id"] = trace_id
        return self.agent_chat(context, agent_id, args=args, blocking_requested=False)

    def stop_app(self, context: RequestContext, app_id: str, task_id: str, *, modes: tuple[AppMode, ...]) -> None:
        """Validate visibility before stopping. Chatflow cancellation checks the persisted account owner."""
        mode = self.admission.require_mode(context, app_id, modes=modes)
        if mode == AppMode.ADVANCED_CHAT:
            self.tasks.stop_workflow_task(
                tenant_id=context.active_workspace_id,
                app_id=app_id,
                task_id=task_id,
                app_mode=mode,
                owner=(CreatorUserRole.ACCOUNT, context.account_id),
            )
        else:
            self.tasks.stop_task(task_id, InvokeFrom.DEBUGGER, context.account_id)

    def stop_agent(self, context: RequestContext, agent_id: str, task_id: str) -> None:
        """Only signal a debugger task after resolving the Agent under the active workspace."""
        self.resolve_agent(context, agent_id)
        self.tasks.stop_task(task_id, InvokeFrom.DEBUGGER, context.account_id)
