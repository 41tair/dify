"""Stable actors and read results for versioned and shared Human Input endpoints."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from pydantic import BaseModel

from domain.human_input.recipients import RecipientType
from domain.human_input_v2.values import TenantId


@dataclass(frozen=True, slots=True)
class WebAppFormActor:
    """App-owned EndUser established by passport or OpenAPI authentication."""

    tenant_id: TenantId
    app_id: str
    end_user_id: str


@dataclass(frozen=True, slots=True)
class ServiceAPIFormActor:
    """App ownership established by the Service API bearer token.

    The caller may submit for a different EndUser than the run initiator.
    EndUser attribution is recorded separately from the recipient grant.
    """

    tenant_id: TenantId
    app_id: str


class FormOwner(Protocol):
    @property
    def app_id(self) -> str: ...
    @property
    def tenant_id(self) -> str: ...


class FormV1(FormOwner, Protocol):
    @property
    def id(self) -> str: ...
    @property
    def recipient_type(self) -> RecipientType | None: ...
    @property
    def submitted(self) -> bool: ...
    @property
    def expiration_time(self) -> datetime: ...
    def get_definition(self) -> BaseModel: ...


@dataclass(frozen=True, slots=True)
class FormDefinitionV1:
    """A detached v1 payload. OpenAPI retains stored inputs while the other surfaces resolve options."""

    payload: dict[str, Any]
    expiration_time: datetime


class FormSurfaceMismatchError(Exception):
    """OpenAPI may disclose a disallowed surface only inside the caller's own app."""


class FormSiteUnavailableError(Exception):
    """The admitted public token has no live site or workspace."""


class ForeignConsoleFormError(Exception):
    """Console historically distinguishes foreign apps from undiscoverable recipients."""


class FrozenForm[T](FormOwner, Protocol):
    """Fields required from an authorized v2 snapshot. Its storage model stays private to the reader."""

    @property
    def resolved_form(self) -> T: ...
    @property
    def expiration_time(self) -> datetime: ...
    @property
    def global_timeout_deadline(self) -> datetime: ...


@dataclass(frozen=True, slots=True)
class FrozenDefinition[T]:
    resolved_form: T
    expiration_time: datetime

    @classmethod
    def from_form(cls, form: FrozenForm[T]) -> "FrozenDefinition[T]":
        """Expose the frozen presentation until the earlier of its local and global deadlines."""
        return cls(form.resolved_form, min(form.expiration_time, form.global_timeout_deadline))
