"""Mode policy and task control for admitted installations and trials."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from enums.app import AppMode
from enums.creator import CreatorUserRole
from runtime_contracts.generation import InvokeFrom
from services.entities.explore import (
    ExploreApp,
    ExploreNotChatError,
    ExploreNotCompletionError,
    ExploreNotWorkflowError,
    GenerationResponse,
    InstalledAppRef,
    TrialAppRef,
)


def require_chat(app: ExploreApp) -> None:
    """Accept chat, agent-chat and advanced-chat. Only trial execution admits standalone agents."""
    if app.app_mode == AppMode.AGENT and isinstance(app, TrialAppRef):
        return
    if app.app_mode not in (AppMode.CHAT, AppMode.AGENT_CHAT, AppMode.ADVANCED_CHAT):
        raise ExploreNotChatError(f"App {app.app_id} is not a chat app")


def require_completion(app: ExploreApp) -> None:
    """Reject non-completion apps before task, generation or saved-message operations."""
    if app.app_mode != AppMode.COMPLETION:
        raise ExploreNotCompletionError(f"App {app.app_id} is not a completion app")


def require_workflow(app: ExploreApp) -> None:
    """Reject non-workflow apps before generation, charging or task control."""
    if app.app_mode != AppMode.WORKFLOW:
        raise ExploreNotWorkflowError(f"App {app.app_id} is not a workflow app")


class ExploreGenerationRuntime[AppRef: ExploreApp](Protocol):
    def generate(
        self,
        *,
        app: AppRef,
        account_id: str,
        args: Mapping[str, object],
        streaming: bool,
    ) -> GenerationResponse:
        """Generate for the admitted app and account, releasing transactions before stream consumption."""
        ...


class ExploreTaskControl(Protocol):
    def stop_task(self, *, task_id: str, invoke_from: InvokeFrom, user_id: str) -> bool:
        """Signal the requesting account's task through the existing stop transport."""
        ...

    def stop_workflow_task(
        self, *, tenant_id: str, app_id: str, task_id: str, app_mode: AppMode, owner: tuple[CreatorUserRole, str]
    ) -> bool:
        """Stop within the app owner's workspace, checking the initiating account."""
        ...


@dataclass(frozen=True, slots=True)
class ExploreTasks:
    """Cancellation requires admission but neither reserves a trial nor updates installation usage."""

    tasks: ExploreTaskControl

    def stop_completion(self, app: InstalledAppRef, *, account_id: str, task_id: str) -> None:
        """For an admitted completion installation, signal only the caller's task."""
        require_completion(app)
        self.tasks.stop_task(task_id=task_id, invoke_from=InvokeFrom.EXPLORE, user_id=account_id)

    def stop_chat(self, app: ExploreApp, *, account_id: str, task_id: str) -> None:
        """Route chatflow cancellation to durable task control, retaining account ownership for every chat mode."""
        require_chat(app)
        if app.app_mode == AppMode.ADVANCED_CHAT:
            self._stop_workflow(app, task_id=task_id, owner=(CreatorUserRole.ACCOUNT, account_id))
        else:
            self.tasks.stop_task(task_id=task_id, invoke_from=InvokeFrom.EXPLORE, user_id=account_id)

    def stop_workflow(self, app: ExploreApp, *, account_id: str, task_id: str) -> None:
        """Stop only the initiating account’s workflow after installation or trial admission."""
        require_workflow(app)
        self._stop_workflow(app, task_id=task_id, owner=(CreatorUserRole.ACCOUNT, account_id))

    def _stop_workflow(self, app: ExploreApp, *, task_id: str, owner: tuple[CreatorUserRole, str]) -> None:
        """Scope the durable stop to the target app's workspace even for cross-workspace installations."""
        self.tasks.stop_workflow_task(
            tenant_id=app.app_owner_tenant_id,
            app_id=app.app_id,
            task_id=task_id,
            app_mode=AppMode(app.app_mode),
            owner=owner,
        )
