"""Shared response and mode errors for installed and trial execution."""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class InstalledAppRef:
    """Installation and app identity captured during request admission.

    tenant_id identifies the installing workspace; app_owner_tenant_id is the
    actual app owner's workspace and may differ for cross-workspace installs.
    """

    id: str
    app_id: str
    tenant_id: str
    app_owner_tenant_id: str
    app_mode: str


class InstalledAppNotFoundError(LookupError):
    """The workspace installation or its target app no longer exists."""


class InstalledAppAccessDeniedError(PermissionError):
    """The current account cannot access the installed app."""


@dataclass(frozen=True)
class TrialAppRef:
    app_id: str
    tenant_id: str
    app_mode: str

    @property
    def app_owner_tenant_id(self) -> str:
        """A trial always executes in the workspace that owns the listed app."""
        return self.tenant_id


@dataclass(frozen=True)
class TrialAppAccessSnapshot:
    """A missing count means no charge has ever been kept for this account and listing."""

    app: TrialAppRef
    trial_limit: int
    used_count: int | None


class TrialAppUnavailableError(Exception):
    """The requested app is unavailable for trial execution."""


class TrialAppUsageLimitExceededError(Exception):
    """The account has exhausted the requested app's trial allowance."""


type ExploreApp = InstalledAppRef | TrialAppRef


class GenerationStream(Protocol):
    def __iter__(self) -> Iterator[str]: ...

    def __next__(self) -> str: ...

    def close(self) -> None: ...


type GenerationResponse = Mapping[str, object] | GenerationStream


class ExploreNotCompletionError(ValueError):
    """The admitted app cannot serve completion requests."""


class ExploreNotChatError(ValueError):
    """The admitted app cannot serve chat requests on this surface."""


class ExploreNotWorkflowError(ValueError):
    """The admitted app cannot serve workflow requests."""
