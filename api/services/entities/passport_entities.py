"""Framework-neutral data contracts for Web Passport admission and issuance."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from pydantic import BaseModel, ConfigDict

from enums import WebAppAccessMode
from services.entities.account_login_entities import LoginMode


@dataclass(frozen=True, slots=True)
class WebAppGrant:
    """Verified passport claims needed to check current Enterprise access."""

    access_mode: WebAppAccessMode
    user_id: str | None
    granted_at: datetime | None


@dataclass(frozen=True, slots=True)
class WebPassportApp:
    """Published application snapshot. Keep the selected version stable while a generation request is parsed."""

    id: str
    tenant_id: str
    mode: str
    name: str
    app_model_config_id: str | None
    workflow_id: str | None
    max_active_requests: int | None
    tracing: str | None = field(repr=False)
    enable_site: bool = True
    enable_api: bool = False


class EndUserIdentity(Protocol):
    id: str
    external_user_id: str | None
    app_id: str | None
    tenant_id: str
    session_id: str
    account_id: str | None
    name: str | None
    _is_anonymous: bool

    @property
    def type(self) -> str: ...


@dataclass(frozen=True, slots=True)
class WebPassportEndUser:
    """Persisted actor scoped to one app. Guest identities have no Account link."""

    id: str
    app_id: str
    tenant_id: str
    type: str
    session_id: str = field(repr=False)
    account_id: str | None = field(repr=False)
    external_user_id: str | None = field(repr=False)
    name: str | None = field(repr=False)
    anonymous: bool

    @classmethod
    def from_identity(cls, user: EndUserIdentity) -> "WebPassportEndUser":
        """Snapshot a scoped login after admission. Unbound users cannot start a generation."""
        if user.app_id is None:
            raise ValueError("Generation requires an app-scoped end user.")
        return cls(
            id=user.id,
            app_id=user.app_id,
            tenant_id=user.tenant_id,
            type=user.type,
            account_id=user.account_id,
            session_id=user.session_id,
            external_user_id=user.external_user_id,
            name=user.name,
            anonymous=user._is_anonymous,
        )


@dataclass(frozen=True, slots=True)
class WebPassportIdentity:
    """One live site, its owner-scoped actor and the verified grant when Enterprise auth is enabled."""

    app_code: str
    app: WebPassportApp
    end_user: WebPassportEndUser
    grant: WebAppGrant | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class WebAppRecord:
    site_id: str
    app_id: str
    tenant_id: str
    app_code: str


@dataclass(frozen=True, slots=True)
class EndUserRecord:
    id: str


@dataclass(frozen=True, slots=True)
class WebPassportEndUserResolution:
    app_active: bool
    end_user: EndUserRecord | None


@dataclass(frozen=True, slots=True)
class WebPassportRequest:
    app_code: str
    user_session_id: str | None
    access_token: str | None
    mode: LoginMode = LoginMode.CONSOLE


@dataclass(frozen=True, slots=True)
class WebPassportResult:
    access_token: str


class WebAppLoginClaims(BaseModel):
    sub: str | None = None
    token_source: str | None = None
    user_id: str | None = None
    end_user_id: str | None = None
    session_id: str | None = None
    auth_type: str | None = None
    exp: int | None = None

    model_config = ConfigDict(extra="ignore")

    @property
    def account_id(self) -> str | None:
        return self.user_id if self.token_source is None or self.auth_type == "internal" else None
