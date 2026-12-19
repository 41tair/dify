"""Issue and verify email proof; Submission owns accepting the form and success audit."""

import secrets
from dataclasses import dataclass

from services.human_input_v2.form_errors import EmailOtpError, OtpFailure
from services.human_input_v2.otp_contracts import (
    AccessChallenge,
    Challenges,
    EmailChallenge,
    ExternalContactChallenge,
    ExternalContactSubject,
    OtpMail,
    ProofRecords,
    VerificationStatus,
    VerifiedEmail,
)


@dataclass(frozen=True, slots=True)
class EmailOtpService:
    records: ProofRecords
    challenges: Challenges
    mail: OtpMail

    def request_access(self, form_token: str, *, ip_address: str | None = None) -> AccessChallenge:
        """Authorize a current email recipient before spending quota and return the live proof lifetime."""
        delivery, subject, _ = self.records.authorize(form_token)
        if not self.mail.available():
            raise EmailOtpError(OtpFailure.UNAVAILABLE)
        wait = self.challenges.acquire(delivery.id)
        if wait:
            raise EmailOtpError(OtpFailure.RATE_LIMIT, wait)
        token = secrets.token_urlsafe(32)
        otp = f"{secrets.randbelow(1_000_000):06d}"
        if isinstance(subject, ExternalContactSubject):
            challenge = ExternalContactChallenge(contact_id=subject.contact_id, email=subject.email, otp=otp)
        else:
            challenge = EmailChallenge(email=subject.email, otp=otp)
        self.challenges.create(delivery.id, token, challenge)
        # Authorization transaction is already closed before external I/O.
        try:
            self.mail.send(subject.email, otp)
        except EmailOtpError:
            self.cleanup(delivery.id, token)
            raise EmailOtpError(OtpFailure.DELIVERY, self.challenges.retry_after(delivery.id)) from None
        # Sending is an external side effect. Commit its audit even when the
        # challenge expires or Redis becomes unavailable before the response.
        self.records.sent(delivery, subject.email, ip_address)
        remaining = self.challenges.remaining(delivery.id, token)
        if remaining <= 0:
            raise EmailOtpError(OtpFailure.CHALLENGE_EXPIRED)
        return AccessChallenge(
            challenge_token=token,
            expires_in_seconds=remaining,
            resend_after_seconds=self.challenges.retry_after(delivery.id),
        )

    def verify(
        self, form_token: str, *, challenge_token: str | None, otp_code: str | None, ip_address: str | None
    ) -> VerifiedEmail:
        """Verify against current recipient identity without consuming proof on a rejected write."""
        delivery, subject, app_id = self.records.authorize(form_token, submitting=True, ip_address=ip_address)
        reason = None
        if not challenge_token or not otp_code:
            reason = OtpFailure.INVALID
        else:
            try:
                status = self.challenges.verify(delivery.id, challenge_token, subject, otp_code)
            except EmailOtpError:
                reason = OtpFailure.UNAVAILABLE
            else:
                match status:
                    case VerificationStatus.VERIFIED:
                        return VerifiedEmail(delivery, subject, app_id, challenge_token)
                    case VerificationStatus.INVALID:
                        reason = OtpFailure.INVALID
                    case VerificationStatus.STALE:
                        reason = OtpFailure.STALE
                    case VerificationStatus.EXPIRED:
                        reason = OtpFailure.CHALLENGE_EXPIRED
        assert reason is not None
        self.records.rejected(delivery, subject.email, ip_address, reason)
        raise EmailOtpError(reason)

    def cleanup(self, delivery_id: str, challenge_token: str) -> None:
        """After acceptance or failed delivery remove only the affected challenge."""
        self.challenges.cleanup(delivery_id, challenge_token)
