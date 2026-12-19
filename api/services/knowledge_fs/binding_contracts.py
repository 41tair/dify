"""Signed KnowledgeFS tenant binding messages and public failure categories."""

from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class InvalidBindingSignatureError(Exception):
    """Reject stale, unsigned or replayed requests without performing any cluster operations."""


class TidbVectorAdmission(BaseModel):
    """A deterministic batch fingerprint keeps existing quota reservations idempotent."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    batch_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    point_count: int = Field(ge=1, le=64)
    dimension: int = Field(ge=1, le=16384)


class TidbBindingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    tenant_id: str = Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
    allow_create: bool
    issued_at: int
    nonce: str = Field(pattern=r"^[0-9a-f]{32}$")
    admission: TidbVectorAdmission | None = None
    admission_only: bool = False

    @model_validator(mode="after")
    def validate_operation(self) -> Self:
        """Only vector writes can request admission. A cache hit must still describe the batch."""
        if self.admission is not None and not self.allow_create:
            raise ValueError("Only writes can request admission")
        if self.admission_only and self.admission is None:
            raise ValueError("Admission requires a batch")
        return self


class BindingDisabledError(Exception):
    """No authenticated binding endpoint is configured."""


class BindingAuthorizationUnavailableError(Exception):
    """The signature or nonce verification service failed."""


class BindingPendingError(Exception):
    """A pending allocation is retryable only for a request that allowed creation."""

    def __init__(self, *, allow_create: bool) -> None:
        """Preserve the verified caller's provisioning permission for retry handling."""
        super().__init__()
        self.allow_create = allow_create


class BindingUnavailableError(Exception):
    """No complete sealed response could be provided."""
