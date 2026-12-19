"""Generate responses and record usage for an admitted trial app."""

from collections.abc import Mapping

from runtime_contracts.generation import GenerationResponse
from services.entities.explore import TrialAppRef
from services.explore.runtime import ExploreGenerationRuntime, require_chat, require_completion, require_workflow
from services.trial_app_usage import TrialAppUsage


class TrialAppGenerationService:
    def __init__(self, *, runtime: ExploreGenerationRuntime[TrialAppRef], usage: TrialAppUsage) -> None:
        self._runtime: ExploreGenerationRuntime[TrialAppRef] = runtime
        self._usage: TrialAppUsage = usage

    def generate_chat(
        self, *, trial_app: TrialAppRef, account_id: str, args: Mapping[str, object]
    ) -> GenerationResponse:
        """Validate trial chat mode before invoking the runtime or recording usage."""
        require_chat(trial_app)
        return self._generate(
            trial_app=trial_app, account_id=account_id, args={**args, "auto_generate_name": False}, streaming=True
        )

    def generate_completion(
        self, *, trial_app: TrialAppRef, account_id: str, args: Mapping[str, object]
    ) -> GenerationResponse:
        """Validate trial completion mode before invoking the runtime or recording usage."""
        require_completion(trial_app)
        return self._generate(
            trial_app=trial_app,
            account_id=account_id,
            args={**args, "auto_generate_name": False},
            streaming=args.get("response_mode") == "streaming",
        )

    def generate_workflow(
        self, *, trial_app: TrialAppRef, account_id: str, args: Mapping[str, object]
    ) -> GenerationResponse:
        """Validate trial workflow mode before invoking the runtime or recording usage."""
        require_workflow(trial_app)
        return self._generate(trial_app=trial_app, account_id=account_id, args=args, streaming=True)

    def _generate(
        self, *, trial_app: TrialAppRef, account_id: str, args: Mapping[str, object], streaming: bool
    ) -> GenerationResponse:
        # Successful stream creation consumes the trial before the caller starts reading SSE.
        with self._usage.reserve(app_id=trial_app.app_id, account_id=account_id):
            return self._runtime.generate(app=trial_app, account_id=account_id, args=args, streaming=streaming)
