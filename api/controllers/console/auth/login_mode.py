"""Deployment admission shared by the existing Account login transports."""

from werkzeug.exceptions import Forbidden

from services.entities.account_login_entities import LoginMode
from services.system_feature_service import SystemFeatureService


def require_login_mode(mode: LoginMode, *, invite_token: str | None = None) -> None:
    """Reject disabled End User login before checking incompatible workspace invitations."""
    if mode != LoginMode.END_USER:
        return
    if not SystemFeatureService.is_end_user_login_enabled():
        raise Forbidden("End User login is not enabled.")
    if invite_token is not None:
        raise ValueError("End User login cannot accept a workspace invitation.")
