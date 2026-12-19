"""Start an admitted OpenAPI stream, with the same audit contract for jobs and SSE."""

from collections.abc import Iterable, Mapping
from typing import Protocol

from enums.app import AppMode
from libs.stream import close_stream
from runtime_contracts.generation import InvokeFrom
from services.run_job.contracts import JobOwner, RunPlan


class RunAppUnavailableError(Exception):
    """The admitted app is no longer available in the selected workspace."""


class RunCallerMissingError(Exception):
    """The admitted actor disappeared before generation."""


class RunRuntime(Protocol):
    def generate(
        self,
        *,
        owner: JobOwner,
        mode: AppMode,
        resource_access: bool,
        args: Mapping[str, object],
        invoke_from: InvokeFrom,
        plan: RunPlan | None,
    ) -> Iterable[str]:
        """Return an accepted stream with no open launch transaction."""


class RunAudit(Protocol):
    def __call__(self, *, app_id: str, tenant_id: str, caller_kind: str, mode: str, surface: str) -> None: ...


class OpenApiRunService:
    def __init__(self, *, runtime: RunRuntime, audit: RunAudit) -> None:
        self._runtime = runtime
        self._audit = audit

    def generate(
        self,
        *,
        owner: JobOwner,
        mode: AppMode,
        resource_access: bool,
        args: Mapping[str, object],
        invoke_from: InvokeFrom,
        plan: RunPlan | None,
    ) -> Iterable[str]:
        """Start one authorized run and audit acceptance before handing off the stream.

        Only a new graph job supplies a plan. Replays and reconnects never enter this method.
        """
        frames = self._runtime.generate(
            owner=owner,
            mode=mode,
            resource_access=resource_access,
            args=args,
            invoke_from=invoke_from,
            plan=plan,
        )
        try:
            self._audit(
                app_id=owner.app_id,
                tenant_id=owner.tenant_id,
                caller_kind=owner.caller_role,
                mode=mode.value,
                surface="apps",
            )
        except BaseException:
            close_stream(frames)
            raise
        return frames
