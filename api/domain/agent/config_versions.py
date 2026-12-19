"""Version policy shared by Composer, draft preparation and config asset reads."""


def is_stale_inline_draft(*, scope: str, active_snapshot_id: str | None, base_snapshot_id: str | None) -> bool:
    """An inline draft from an older publication must yield to the current snapshot."""
    return scope == "workflow_only" and bool(active_snapshot_id) and base_snapshot_id != active_snapshot_id
