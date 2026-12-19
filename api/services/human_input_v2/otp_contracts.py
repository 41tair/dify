"""Proof identity and side effects shared by public access and submission."""

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Annotated, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from domain.human_input_v2.delivery import Delivery
from services.human_input_v2.form_errors import OtpFailure


class EmailSubject(BaseModel):
    model_config = ConfigDict(frozen=True)

    type: Literal["email"] = "email"
    email: str


class ExternalContactSubject(BaseModel):
    model_config = ConfigDict(frozen=True)

    type: Literal["external_contact"] = "external_contact"
    contact_id: str
    email: str


type EmailOtpSubject = Annotated[EmailSubject | ExternalContactSubject, Field(discriminator="type")]


class EmailChallenge(EmailSubject):
    otp: str = Field(repr=False)


class ExternalContactChallenge(ExternalContactSubject):
    otp: str = Field(repr=False)


type EmailOtpChallenge = Annotated[EmailChallenge | ExternalContactChallenge, Field(discriminator="type")]


class VerificationStatus(StrEnum):
    VERIFIED = "verified"
    INVALID = "invalid"
    STALE = "stale"
    EXPIRED = "expired"


class AccessChallenge(BaseModel):
    challenge_token: str = Field(repr=False)
    expires_in_seconds: int
    resend_after_seconds: int


@dataclass(frozen=True)
class VerifiedEmail:
    delivery: Delivery
    subject: EmailOtpSubject
    # The app owner resolved while verifying the delivery, never supplied by the client.
    app_id: str
    challenge_token: str = field(repr=False)


@dataclass(frozen=True)
class OtpMail:
    available: Callable[[], bool]
    send: Callable[[str, str], None] = field(repr=False)


class ProofRecords(Protocol):
    def authorize(
        self, form_token: str, *, submitting: bool = False, ip_address: str | None = None
    ) -> tuple[Delivery, EmailOtpSubject, str]: ...
    def sent(self, delivery: Delivery, email: str, ip_address: str | None) -> None: ...
    def rejected(self, delivery: Delivery, email: str, ip_address: str | None, reason: OtpFailure) -> None: ...


class Challenges(Protocol):
    def acquire(self, delivery_id: str) -> int: ...
    def create(self, delivery_id: str, token: str, challenge: EmailOtpChallenge) -> None: ...
    def verify(self, delivery_id: str, token: str, subject: EmailOtpSubject, otp: str) -> VerificationStatus: ...
    def remaining(self, delivery_id: str, token: str) -> int: ...
    def retry_after(self, delivery_id: str) -> int: ...
    def cleanup(self, delivery_id: str, challenge_token: str) -> None: ...
