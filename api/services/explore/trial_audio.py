"""Account for trial speech through output preparation, before any response stream is consumed."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from services.app.audio.contracts import AudioAppRef, AudioOutput, AudioUpload, SpeechRequest
from services.entities.explore import TrialAppRef
from services.entities.message_entities import MessageAccount
from services.trial_app_usage import TrialAppUsage


class PublishedTrialAudio(Protocol):
    def transcript_asr(self, *, app: AudioAppRef, audio: AudioUpload | None) -> dict[str, str]:
        """Recheck publication and speech access before transcribing the submitted audio."""
        ...

    def transcript_tts(self, *, app: AudioAppRef, actor: MessageAccount, request: SpeechRequest) -> AudioOutput | None:
        """Check publication and actor ownership and return None when there is no answer to synthesize."""
        ...


@dataclass(frozen=True, slots=True)
class TrialAudio:
    usage: TrialAppUsage
    audio: PublishedTrialAudio

    def transcribe[T](
        self, app: TrialAppRef, *, account_id: str, audio: AudioUpload | None, render: Callable[[dict[str, str]], T]
    ) -> T:
        """Reserve after multipart parsing. Refund provider, upload validation or transcript rendering failures."""
        with self.usage.reserve(app_id=app.app_id, account_id=account_id):
            transcript = self.audio.transcript_asr(
                app=AudioAppRef(app.app_id, app.tenant_id, app.app_mode), audio=audio
            )
            return render(transcript)

    def synthesize[T](
        self, app: TrialAppRef, *, account_id: str, request: SpeechRequest, render: Callable[[AudioOutput | None], T]
    ) -> T:
        """Keep the reservation through initial MIME inspection and refund missing or failed outputs.

        A prepared stream belongs to the caller. Later consumption and closure do not affect usage.
        """
        with self.usage.reserve(app_id=app.app_id, account_id=account_id) as reservation:
            output = self.audio.transcript_tts(
                app=AudioAppRef(app.app_id, app.tenant_id, app.app_mode),
                actor=MessageAccount(account_id),
                request=request,
            )
            if output is None:
                reservation.cancel()
            return render(output)
