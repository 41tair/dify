"""Console plugin icon links shared by trigger logs and provider views."""

from yarl import URL

from configs import dify_config


def plugin_icon_url(tenant_id: str, filename: str) -> str:
    """Preserve configured base paths and encode both query parameters."""
    prefix = URL(dify_config.CONSOLE_API_URL or "/") / "console" / "api" / "workspaces" / "current" / "plugin" / "icon"
    return str(prefix % {"tenant_id": tenant_id, "filename": filename})
