"""Identity materialized before an inner API callback enters its handler."""

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class InnerEndUser:
    """Persisted EndUser, including the login fields used by existing signal receivers.

    Tenant-wide callers may have no app. Name, external identity and linked
    account are absent when the corresponding association has never been set.
    """

    id: str
    tenant_id: str
    session_id: str
    type: str
    app_id: str | None
    name: str | None
    external_user_id: str | None
    account_id: str | None
    anonymous: bool
    created_at: datetime
    updated_at: datetime
