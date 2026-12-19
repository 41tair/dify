from typing import NamedTuple


class AppRuntimeIdentity(NamedTuple):
    """Detached App ownership and mode for trusted runtime callers."""

    tenant_id: str
    mode: str
