"""Generate completion, chat, and workflow responses for an admitted installation."""

from collections.abc import Mapping
from datetime import datetime
from typing import Protocol

from enums.app import AppMode
from libs.datetime_utils import naive_utc_now
from runtime_contracts.generation import GenerationResponse
from services.end_user_connections.errors import ConnectionConfigurationError
from services.entities.explore import InstalledAppRef
from services.explore.runtime import ExploreGenerationRuntime, require_chat, require_completion, require_workflow


class InstalledAppUsageRecorder(Protocol):
    def record(self, *, installed_app: InstalledAppRef, used_at: datetime) -> None: ...


class InstalledAppGenerationService:
    def __init__(
        self,
        *,
        usage: InstalledAppUsageRecorder,
        runtime: ExploreGenerationRuntime[InstalledAppRef],
    ) -> None:
        self._usage: InstalledAppUsageRecorder = usage
        self._runtime: ExploreGenerationRuntime[InstalledAppRef] = runtime

    def generate_completion(
        self, *, installed_app: InstalledAppRef, account_id: str, args: Mapping[str, object]
    ) -> GenerationResponse:
        """Validate installed completion mode before invoking the runtime or recording usage."""
        require_completion(installed_app)

        return self._generate(
            installed_app=installed_app,
            account_id=account_id,
            args=args,
            streaming=args.get("response_mode") == "streaming",
        )

    def generate_chat(
        self, *, installed_app: InstalledAppRef, account_id: str, args: Mapping[str, object]
    ) -> GenerationResponse:
        """Validate installed chat mode before invoking the runtime or recording usage."""
        if installed_app.app_mode != AppMode.ADVANCED_CHAT and (
            args.get("connection_revision") is not None or args.get("connections") is not None
        ):
            raise ConnectionConfigurationError()
        require_chat(installed_app)

        return self._generate(installed_app=installed_app, account_id=account_id, args=args, streaming=True)

    def generate_workflow(
        self, *, installed_app: InstalledAppRef, account_id: str, args: Mapping[str, object]
    ) -> GenerationResponse:
        """Validate installed workflow mode before invoking the runtime or recording usage."""
        require_workflow(installed_app)

        # Workflow runs do not update installation usage or add chat naming options.
        return self._runtime.generate(
            app=installed_app,
            account_id=account_id,
            args=self._connection_args(installed_app, args),
            streaming=True,
        )

    @staticmethod
    def _connection_args(installed_app: InstalledAppRef, args: Mapping[str, object]) -> Mapping[str, object]:
        if "connection_revision" not in args and "connections" not in args:
            return args
        return {**args, "_installed_app_id": installed_app.id, "_installed_workspace_id": installed_app.tenant_id}

    def _generate(
        self,
        *,
        installed_app: InstalledAppRef,
        account_id: str,
        args: Mapping[str, object],
        streaming: bool,
    ) -> GenerationResponse:
        generation_args = dict(args)
        generation_args["auto_generate_name"] = False

        # Opening an installed app records usage even when generation fails.
        # Commit this independently before entering the generation runtime.
        self._usage.record(installed_app=installed_app, used_at=naive_utc_now())
        return self._runtime.generate(
            app=installed_app,
            account_id=account_id,
            args=self._connection_args(installed_app, generation_args),
            streaming=streaming,
        )
