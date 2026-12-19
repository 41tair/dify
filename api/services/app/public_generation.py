"""Public generation and cancellation for admitted Web and Service API actors."""

from collections.abc import Callable, Mapping
from typing import Protocol

from enums.app import AppMode
from enums.creator import CreatorUserRole
from machinery.context import AppRequestContext
from runtime_contracts.generation import GenerationResponse, InvokeFrom
from services.entities.passport_entities import WebPassportApp, WebPassportEndUser
from services.workflow.run_queries import RunReader, WorkflowRunSnapshot


class AgentBlockingUnsupportedError(ValueError):
    """Agent App currently has no blocking execution protocol."""


class PublicRuntime(Protocol):
    def generate(
        self,
        *,
        app: WebPassportApp,
        actor: WebPassportEndUser,
        args: Mapping[str, object],
        invoke_from: InvokeFrom,
        streaming: bool,
    ) -> GenerationResponse:
        """Validate conversation ownership before dispatch. Return without an open request session."""
        ...


class PublicTasks(Protocol):
    def stop_task(self, task_id: str, invoke_from: InvokeFrom, user_id: str) -> bool: ...

    def stop_workflow_task(
        self,
        *,
        tenant_id: str,
        app_id: str,
        task_id: str,
        app_mode: AppMode,
        owner: tuple[CreatorUserRole, str] | None,
    ) -> bool: ...


class PublicGenerationService:
    def __init__(
        self, *, runtime: PublicRuntime, tasks: PublicTasks, runs: RunReader, version_allowed: Callable[[str], bool]
    ) -> None:
        """Bind runtime, cancellation, run reads and version policy without resource acquisition."""
        self._runtime = runtime
        self._tasks = tasks
        self._runs = runs
        self._version_allowed = version_allowed

    def allows_chat_version(self, app: WebPassportApp, workflow_id: str | None) -> bool:
        """Bill only explicit Chatflow version checks. Default runs and other chat modes skip billing."""
        return app.mode != AppMode.ADVANCED_CHAT or not workflow_id or self.allows_version(app.tenant_id)

    def allows_version(self, tenant_id: str) -> bool:
        """Check only explicitly selected workflow versions, propagating billing failures."""
        return self._version_allowed(tenant_id)

    def workflow_run(self, app: WebPassportApp, run_id: str) -> WorkflowRunSnapshot | None:
        """Read a detached run in the token's app scope. Detail has no end-user selector."""
        return self._runs.run(AppRequestContext(tenant_id=app.tenant_id, app_id=app.id), run_id)

    def generate(
        self, *, app: WebPassportApp, actor: WebPassportEndUser, args: Mapping[str, object], invoke_from: InvokeFrom
    ) -> GenerationResponse:
        """Apply channel defaults to validated input before conversation checks, quotas and dispatch."""
        mode = AppMode.value_of(app.mode)
        web = invoke_from == InvokeFrom.WEB_APP
        if (
            web
            and mode not in {AppMode.ADVANCED_CHAT, AppMode.WORKFLOW}
            and (args.get("connection_revision") is not None or args.get("connections") is not None)
        ):
            raise ValueError("Connection selections require a Chatflow app.")
        if mode == AppMode.AGENT and args.get("response_mode") == "blocking":
            raise AgentBlockingUnsupportedError("Agent App only supports streaming response mode.")
        streaming = (
            mode == AppMode.AGENT or (web and mode == AppMode.WORKFLOW) or args.get("response_mode") == "streaming"
        )
        if mode == AppMode.COMPLETION or (web and mode != AppMode.WORKFLOW):
            args = {**args, "auto_generate_name": False}
        return self._runtime.generate(app=app, actor=actor, args=args, invoke_from=invoke_from, streaming=streaming)

    def stop(self, *, app: WebPassportApp, actor: WebPassportEndUser, task_id: str, invoke_from: InvokeFrom) -> None:
        """Stop scoped message tasks. Workflow stop is app-wide, Chatflow also checks the original EndUser."""
        mode = AppMode.value_of(app.mode)
        if mode in (AppMode.WORKFLOW, AppMode.ADVANCED_CHAT):
            self._tasks.stop_workflow_task(
                tenant_id=app.tenant_id,
                app_id=app.id,
                task_id=task_id,
                app_mode=mode,
                owner=(CreatorUserRole.END_USER, actor.id) if mode == AppMode.ADVANCED_CHAT else None,
            )
        else:
            self._tasks.stop_task(task_id=task_id, invoke_from=invoke_from, user_id=actor.id)
