"""Web admission values for controller tests without a persistence fixture."""

from services.entities.passport_entities import WebPassportApp, WebPassportEndUser


def passport_app(mode: str) -> WebPassportApp:
    """Return a published app with a pointer appropriate to the requested mode."""
    workflow = mode in ("advanced-chat", "workflow")
    return WebPassportApp(
        id="app-1",
        tenant_id="tenant-1",
        mode=mode,
        name="Web App",
        app_model_config_id=None if workflow else "config",
        workflow_id="flow" if workflow else None,
        max_active_requests=0,
        tracing=None,
    )


def passport_user() -> WebPassportEndUser:
    """Return a browser guest in the same app and tenant as passport_app."""
    return WebPassportEndUser(
        id="eu-1",
        app_id="app-1",
        tenant_id="tenant-1",
        type="browser",
        session_id="session",
        account_id=None,
        external_user_id=None,
        name="Web User",
        anonymous=True,
    )
