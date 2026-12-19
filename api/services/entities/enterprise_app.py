"""Enterprise App queries and detached results shared by transport, use cases and persistence."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from enums import IconType

EnterpriseAppSortBy = Literal["created_at", "name"]
EnterpriseAppSortOrder = Literal["asc", "desc"]

# These Studio modes count workflow runs and expose workflow publication state.
WORKFLOW_APP_MODES = frozenset({"workflow", "advanced-chat"})


@dataclass(frozen=True, slots=True)
class EnterpriseAppListParams:
    page: int
    limit: int
    # Empty sequences mean "no filter" for workspace_ids and modes.
    workspace_ids: Sequence[str]
    modes: Sequence[str]
    name: str | None
    sort_by: EnterpriseAppSortBy
    sort_order: EnterpriseAppSortOrder


@dataclass(frozen=True, slots=True)
class EnterpriseAppCreator:
    id: str
    name: str
    email: str


@dataclass(frozen=True, slots=True)
class EnterpriseAppSummary:
    id: str
    name: str
    description: str
    mode: str
    icon_type: IconType | None
    icon: str | None
    icon_background: str | None
    workspace_id: str
    workspace_name: str | None
    # None when the app has no recorded creator or the account was removed.
    created_by: EnterpriseAppCreator | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class EnterpriseAppListItem:
    """App state cheap enough to read for a whole list page."""

    app: EnterpriseAppSummary
    # True exactly when the detail reports a published_version.
    published: bool
    invocation_count: int


@dataclass(frozen=True, slots=True)
class EnterpriseAppPublishedVersion:
    """The workflow or Agent config version the app currently serves."""

    id: str
    # Workflow version string; None for Agent config snapshots, which have none.
    version: str | None
    # The `#N` Studio shows in version history. None for workflows published
    # before version numbering was introduced, and for Agent snapshots that
    # are not in the user-facing history.
    version_number: int | None
    # Workflow version name; None for Agent snapshots, which have none.
    marked_name: str | None
    # Workflow version comment, or the Agent snapshot's version note.
    marked_comment: str | None
    # None when the publisher was not recorded or the account was removed.
    created_by: EnterpriseAppCreator | None
    published_at: datetime


@dataclass(frozen=True, slots=True)
class EnterpriseAppSite:
    enabled: bool
    # None when the app has no Site record.
    code: str | None
    # None when APP_WEB_URL is not configured; the request host is not used
    # because inner API callers reach CE through an internal address.
    app_base_url: str | None


@dataclass(frozen=True, slots=True)
class EnterpriseAppApi:
    enabled: bool
    # None when SERVICE_API_URL is not configured, for the same reason as Site.
    base_url: str | None
    api_key_count: int


@dataclass(frozen=True, slots=True)
class EnterpriseAppMCPServer:
    # Only "active" servers accept MCP calls.
    status: str
    server_code: str


@dataclass(frozen=True, slots=True)
class EnterpriseAppTrigger:
    id: str
    node_id: str | None
    title: str
    trigger_type: str
    provider_name: str | None
    status: str
    # Set only for webhook triggers.
    webhook_url: str | None


@dataclass(frozen=True, slots=True)
class EnterpriseAppRecord:
    """App state the app store reads; invocations come from run and message logs."""

    app: EnterpriseAppSummary
    # None when the app has never been published (workflow and Agent Apps) or
    # has no version concept (legacy chat, completion, and agent-chat Apps).
    # Agent Apps keep reporting the live snapshot after later draft edits, and
    # report None while the active snapshot is a never-published seed, matching
    # what the runtime serves.
    published_version: EnterpriseAppPublishedVersion | None
    # Size of the user-facing version history; 0 for Apps without versions.
    published_version_count: int
    # Web App, Service API, and MCP are None when the published workflow has a
    # trigger entry, because such workflows cannot be run through them.
    site: EnterpriseAppSite | None
    api: EnterpriseAppApi | None
    # Also None when no MCP server was ever created for the app.
    mcp_server: EnterpriseAppMCPServer | None
    triggers: Sequence[EnterpriseAppTrigger]


@dataclass(frozen=True, slots=True)
class EnterpriseAppDetail:
    app: EnterpriseAppSummary
    published_version: EnterpriseAppPublishedVersion | None
    published_version_count: int
    site: EnterpriseAppSite | None
    api: EnterpriseAppApi | None
    mcp_server: EnterpriseAppMCPServer | None
    triggers: Sequence[EnterpriseAppTrigger]
    # Debugger runs are excluded from all invocation fields. Unlike the counts,
    # last_invoked_at is not limited to the invocation window.
    last_invoked_at: datetime | None
    invocation_count: int
    failed_invocation_count: int


@dataclass(frozen=True, slots=True)
class EnterpriseAppListEntry:
    app: EnterpriseAppSummary
    # True exactly when the app's record has a published_version.
    published: bool
