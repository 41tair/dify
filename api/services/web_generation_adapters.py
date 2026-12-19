"""Adapt admitted Web values to the model methods still used by the generation runtime."""

from models.enums import EndUserType
from models.model import App, AppMode, EndUser
from services.entities.passport_entities import WebPassportApp, WebPassportEndUser


def web_generation_models(app: WebPassportApp, user: WebPassportEndUser) -> tuple[App, EndUser]:
    """Use only the authorized publication and actor, without a second lookup or any persistence.

    The generation runtime needs App configuration methods and dispatches by actor class.
    Mixed app or tenant scopes raise ValueError before either input is built.
    These transient inputs must never be saved. Neither is a source for rechecking live access.
    """
    if app.id != user.app_id or app.tenant_id != user.tenant_id:
        raise ValueError("Web generation requires a matching app and end user.")
    return (
        App(
            id=app.id,
            tenant_id=app.tenant_id,
            mode=AppMode(app.mode),
            name=app.name,
            enable_site=True,
            app_model_config_id=app.app_model_config_id,
            workflow_id=app.workflow_id,
            max_active_requests=app.max_active_requests,
            tracing=app.tracing,
        ),
        EndUser(
            id=user.id,
            app_id=user.app_id,
            tenant_id=user.tenant_id,
            type=EndUserType(user.type),
            session_id=user.session_id,
            account_id=user.account_id,
            external_user_id=user.external_user_id,
            name=user.name,
            _is_anonymous=user.anonymous,
        ),
    )
