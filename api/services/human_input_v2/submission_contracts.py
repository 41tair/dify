"""Trusted recipient grants for a single approval and its transaction boundary."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from pydantic import JsonValue

from domain.human_input_v2.entities import IMProvider
from domain.human_input_v2.form import Form
from domain.human_input_v2.values import AccountId, IMChannelId
from graphon.variables.segments import Segment
from machinery.context import AppRequestContext
from services.human_input_v2.form_contracts import ServiceAPIFormActor, WebAppFormActor
from services.human_input_v2.otp_contracts import VerifiedEmail


@dataclass(frozen=True, slots=True)
class IMFormActor:
    """Provider identity established by an authenticated callback in the inbox."""

    channel_id: IMChannelId
    provider: IMProvider
    provider_tenant_id: str
    provider_user_id: str


@dataclass(frozen=True, slots=True)
class OpenAPIInitiator:
    """The admitted app and the caller must both own the initiator delivery."""

    context: AppRequestContext
    actor: AccountId | WebAppFormActor


@dataclass(frozen=True, slots=True)
class ServiceSubmission:
    actor: ServiceAPIFormActor
    end_user_id: str


@dataclass(frozen=True, slots=True)
class EmailSubmission:
    verified: VerifiedEmail
    ip_address: str | None


type Grant = OpenAPIInitiator | ServiceSubmission | EmailSubmission | IMFormActor | WebAppFormActor | AccountId


class FormTransactions(Protocol):
    """Detached reads and one locked acceptance including the caller's success audit."""

    def resolve(self, grant: Grant | ServiceAPIFormActor, token_hash: str) -> Form: ...
    def authorize_public_form(self, *, form_token: str) -> Form: ...
    def record_form_view(self, form: Form, *, ip_address: str | None) -> None: ...
    def ensure_run_not_stopped(self, form: Form) -> None: ...
    def accept(
        self,
        grant: Grant,
        token_hash: str,
        action: str,
        inputs: Mapping[str, JsonValue],
        normalized: Mapping[str, Segment],
    ) -> Form: ...
    def verify_im_callback(self, *, actor: IMFormActor, token_hash: str, ip_address: str | None) -> None: ...
    def submitted_im_form(
        self, *, actor: IMFormActor, token_hash: str, action: str, inputs: Mapping[str, JsonValue]
    ) -> tuple[Form, bool]: ...
