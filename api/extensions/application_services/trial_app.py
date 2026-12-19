"""Composition of Trial App use cases."""

from dataclasses import dataclass

from repositories.trial_app_repository import TrialAppRepository
from services.entities.explore import TrialAppRef
from services.explore.runtime import ExploreGenerationRuntime
from services.explore.trial_audio import PublishedTrialAudio, TrialAudio
from services.trial_app_access_service import TrialAppAccessService
from services.trial_app_generation_service import TrialAppGenerationService
from services.trial_app_usage import TrialAppUsage


@dataclass(frozen=True, slots=True)
class TrialAppServices:
    access: TrialAppAccessService
    generation: TrialAppGenerationService
    audio: TrialAudio


def build_trial_app_services(
    *,
    trial_apps: TrialAppRepository,
    runtime: ExploreGenerationRuntime[TrialAppRef],
    audio: PublishedTrialAudio,
) -> TrialAppServices:
    """Share one trial accounting policy across generation and audio, never with cancellation."""
    usage = TrialAppUsage(trial_apps)
    return TrialAppServices(
        access=TrialAppAccessService(apps=trial_apps),
        generation=TrialAppGenerationService(
            runtime=runtime,
            usage=usage,
        ),
        audio=TrialAudio(usage=usage, audio=audio),
    )
