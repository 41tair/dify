"""Frozen delivery targets, proof types and issued delivery identities."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, JsonValue, NaiveDatetime

from domain.human_input_v2.entities import IMProvider
from domain.human_input_v2.im_provider import MessageLocator
from domain.human_input_v2.values import IMBindingId, RecipientId, TenantId


class SubmissionAuthType(StrEnum):
    # CONSOLE means that this delivery is authenticated with
    # console session. It requires an assoiciated Dify `Account`.
    CONSOLE = "console"

    # WEB_APP means that this delivery is authenticated with web app
    # session. It requires an assoiciated `Enduser`.
    #
    # Please note that service API also uses `WEB_APP` auth type.
    WEB_APP = "web_app"

    # IM means that this delivery should be authenticated by correponding
    # IM events. For example, the deliveried card should generate an IM callback /
    # streaming event. The Dify instance consumes the event and determines
    # whether it is a valid submission. It requires an associated IM user.
    IM = "im"

    # IM means that this delivery must be authenticated by send an OTP email
    # to the corresponding email address. This auth type has no assoicated Dify or IM
    # identity.
    EMAIL_OTP = "email_otp"


class DeliveryTargetType(StrEnum):
    IM_USER = "im_user"
    EMAIL = "email"
    INITIATOR = "initiator"


class IMMessageType(StrEnum):
    CARD = "card"
    LINK = "link"


class IMUserTargetSnapshot(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True, strict=True, validate_default=True)

    type: Literal[DeliveryTargetType.IM_USER] = DeliveryTargetType.IM_USER

    im_provider: IMProvider
    im_tenant_id: str
    im_provider_user_id: str
    im_binding_id: IMBindingId
    # Records the assessed presentation; auth_type governs submission.
    message_type: IMMessageType = Field(strict=False)
    # None until the provider confirms acceptance. Preserve the opaque value.
    message_locator: MessageLocator | None = None


class EmailTargetSnapshot(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True, strict=True, validate_default=True)

    type: Literal[DeliveryTargetType.EMAIL] = DeliveryTargetType.EMAIL

    email_address: EmailStr


class InitiatorSnapshot(BaseModel):
    """Delivery through the already-established initiator interaction surface."""

    model_config = ConfigDict(extra="allow", frozen=True, strict=True, validate_default=True)

    type: Literal[DeliveryTargetType.INITIATOR] = DeliveryTargetType.INITIATOR
    # Store tenant-encrypted ciphertext, never plaintext.
    protected_form_token: str = Field(repr=False)


type TargetSnapshot = Annotated[
    IMUserTargetSnapshot | EmailTargetSnapshot | InitiatorSnapshot,
    Field(discriminator="type"),
]


@dataclass(frozen=True, slots=True)
class DeliveryCreateParams:
    """Resolved, validated access data; raw tokens and credentials stay with callers."""

    recipient_id: RecipientId
    token_hash: str
    auth_type: SubmissionAuthType
    target_snapshot: TargetSnapshot


@dataclass(frozen=True, slots=True)
class Delivery:
    """Delivery snapshot with frozen access facts and its accepted message identity."""

    id: str
    tenant_id: TenantId
    form_id: str
    recipient_id: RecipientId
    token_hash: str
    auth_type: SubmissionAuthType
    target_snapshot: TargetSnapshot
    created_at: NaiveDatetime
    updated_at: NaiveDatetime


class HumanInputDeliveryError(Exception):
    """No delivery succeeded; the node must emit failed execution, not pause."""


class DeliveryStatus(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class DeliveryAttemptCreateParams:
    """Completed send result; the caller supplies operator-safe error details."""

    status: DeliveryStatus
    error_message: str | None
    response: Mapping[str, JsonValue]


@dataclass(frozen=True, slots=True)
class DeliveryAttempt:
    id: str
    tenant_id: TenantId
    form_id: str
    delivery_id: str
    status: DeliveryStatus
    error_message: str | None
    response: Mapping[str, JsonValue]
    created_at: NaiveDatetime
    updated_at: NaiveDatetime
