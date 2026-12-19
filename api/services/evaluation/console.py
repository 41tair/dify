"""Admission, upload reads and run commands for non-knowledge evaluation targets."""

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

from domain.evaluation.evaluation_entity import EvaluationRunRequest
from enums.app import AppMode
from machinery.context import RequestContext
from services.app.console_admission import ConsoleAppVisibility
from services.errors.evaluation import EvaluationNotFoundError


class TargetKind(StrEnum):
    APPS = "apps"
    SNIPPETS = "snippets"
    AGENTS = "agents"


@dataclass(frozen=True, slots=True)
class EvaluationTarget:
    context: RequestContext
    kind: TargetKind
    id: str

    @property
    def workspace_id(self) -> str:
        return self.context.active_workspace_id


class InvalidEvaluationTargetError(ValueError):
    """The visible app cannot be evaluated."""


class EvaluationUploadError(ValueError):
    """A run file is absent from the snapshot or cannot be read."""


@dataclass(frozen=True, slots=True)
class EvaluationUpload:
    key: str
    name: str


class EvaluationSources(Protocol):
    def associated_targets(self, context: RequestContext, workflow_id: str) -> list[dict[str, str]] | None: ...

    def exists(self, target: EvaluationTarget) -> bool: ...

    def upload(self, workspace_id: str, file_id: str) -> EvaluationUpload | None: ...

    def retry_file(self, target: EvaluationTarget, run_id: str) -> str | None: ...


class RunCommands(Protocol):
    def start(
        self, target: EvaluationTarget, request: EvaluationRunRequest, data: bytes, name: str
    ) -> dict[str, Any]: ...

    def retry(self, target: EvaluationTarget, run_id: str, data: bytes, name: str) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class EvaluationConsole:
    apps: ConsoleAppVisibility
    sources: EvaluationSources
    commands: RunCommands
    read_file: Callable[[str], bytes]

    def admit(self, context: RequestContext, kind: TargetKind, target_id: str) -> EvaluationTarget:
        """After target RBAC, hide missing and foreign targets before checking a visible app's mode."""
        target = EvaluationTarget(context, kind, target_id)
        if kind == TargetKind.APPS:
            mode = self.apps.find_console_mode(workspace_id=target.workspace_id, app_id=target_id)
            if mode is not None and mode != AppMode.WORKFLOW:
                raise InvalidEvaluationTargetError("Only workflow apps support evaluation.")
            found = mode is not None
        else:
            found = self.sources.exists(target)
        if not found:
            raise EvaluationNotFoundError("Evaluation target not found.")
        return target

    def associated_targets(self, context: RequestContext, workflow_id: str) -> list[dict[str, str]]:
        """Return an empty page for an unreferenced evaluator, hiding absent or unpublished apps."""
        items = self.sources.associated_targets(context, workflow_id)
        if items is None:
            raise EvaluationNotFoundError("Evaluation workflow not found.")
        return items

    def _load(self, target: EvaluationTarget, file_id: str) -> tuple[bytes, str]:
        """Resolve ownership before storage IO. A missing, empty or unreadable file never dispatches work."""
        upload = self.sources.upload(target.workspace_id, file_id)
        if upload is None:
            raise EvaluationNotFoundError("Evaluation dataset file not found.")
        try:
            content = self.read_file(upload.key)
        except Exception as exc:
            raise EvaluationUploadError("Failed to read evaluation dataset file.") from exc
        if not content:
            raise EvaluationUploadError("Evaluation dataset file is empty.")
        return content, upload.name

    def start(self, target: EvaluationTarget, request: EvaluationRunRequest) -> dict[str, Any]:
        """Load the caller's workspace file before entering the configuration and dispatch transaction."""
        content, name = self._load(target, request.file_id)
        return self.commands.start(target, request, content, name)

    def retry(self, target: EvaluationTarget, run_id: str) -> dict[str, Any]:
        """Use the original scoped run file but authorize the retry with the current caller."""
        file_id = self.sources.retry_file(target, run_id)
        if not file_id:
            raise EvaluationUploadError("Evaluation run has no dataset file to retry.")
        content, name = self._load(target, file_id)
        return self.commands.retry(target, run_id, content, name)
