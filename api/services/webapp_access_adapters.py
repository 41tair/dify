"""Infrastructure adapters for Web app access policy queries."""

import json
import logging
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Protocol, override

import httpx
from pydantic import AwareDatetime, StrictBool, TypeAdapter, ValidationError

from enums import WebAppAccessMode
from services.enterprise.enterprise_service import EnterpriseService, WebAppSettings
from services.errors.enterprise import EnterpriseServiceError
from services.webapp_access_query_service import WebAppAccessPolicyGateway, WebAppAccessUnavailableError

# Preserve the log channel used by existing access-mode alerts.
logger = logging.getLogger("extensions.ext_application_services")

_POLICY_ERRORS = (EnterpriseServiceError, httpx.RequestError, json.JSONDecodeError, UnicodeDecodeError, ValidationError)
_permission = TypeAdapter(StrictBool)
_sso_time = TypeAdapter(AwareDatetime)


class EnterpriseWebAppAuthService(Protocol):
    def get_app_access_mode_by_id(self, app_id: str) -> WebAppSettings: ...

    def update_app_access_mode(self, app_id: str, access_mode: str) -> object: ...

    def is_user_allowed_to_access_webapp(self, user_id: str, app_id: str) -> object: ...


class EnterpriseWebAppAccessPolicyGateway(WebAppAccessPolicyGateway):
    def __init__(self, *, webapp_auth: EnterpriseWebAppAuthService) -> None:
        self._webapp_auth = webapp_auth

    @override
    def get_access_mode(self, app_id: str) -> WebAppAccessMode:
        """Return a known Enterprise mode for the selected app or report policy unavailability."""
        try:
            settings = self._webapp_auth.get_app_access_mode_by_id(app_id)
        except _POLICY_ERRORS as error:
            raise WebAppAccessUnavailableError from error
        try:
            if "access_mode" not in settings.model_fields_set:
                raise WebAppAccessUnavailableError
            return WebAppAccessMode(settings.access_mode)
        except ValueError as error:
            raise WebAppAccessUnavailableError from error

    def update_access_mode(self, app_id: str, access_mode: WebAppAccessMode) -> None:
        try:
            self._webapp_auth.update_app_access_mode(app_id, access_mode)
        except _POLICY_ERRORS as error:
            raise WebAppAccessUnavailableError from error

    def sso_updated_at(self, *, external: bool) -> datetime:
        """Return an aware timestamp comparable to the passport grant, or fail closed."""
        try:
            updated_at = (
                EnterpriseService.get_app_sso_settings_last_update_time()
                if external
                else EnterpriseService.get_workspace_sso_settings_last_update_time()
            )
            return _sso_time.validate_python(updated_at, strict=True)
        except (EnterpriseServiceError, httpx.RequestError, TypeError, ValueError):
            raise WebAppAccessUnavailableError from None

    @override
    def is_user_allowed(self, *, user_id: str, app_id: str) -> bool:
        """Accept only a boolean decision for this user and app, never a truthy substitute."""
        try:
            decision = self._webapp_auth.is_user_allowed_to_access_webapp(user_id, app_id)
            return _permission.validate_python(decision)
        except _POLICY_ERRORS as error:
            raise WebAppAccessUnavailableError from error


# TODO: Normalize EnterpriseService.WebAppAuth result/error contracts in the SDK,
# migrate its callers, then inject its batch methods directly and remove these wrappers.
# Define SDK errors for timeouts, transport failures, upstream status and invalid
# responses before adding finer HTTP mappings; these wrappers report unavailability.
# Validate required fields and real booleans there, replacing legacy permission
# truthiness conversion. Missing fields currently become False, {} or a default mode.
# Replace response-shape ValueError/KeyError/AttributeError with typed SDK errors;
# ordinary ValueError can still reach the global 400 invalid_param handler. The
# lost field information cannot be recovered by translating exceptions here.
def batch_get_enterprise_webapp_access_modes(*, app_ids: Sequence[str]) -> Mapping[str, WebAppAccessMode]:
    """Map known Enterprise modes for a batch and propagate dependency failures."""
    try:
        settings = EnterpriseService.WebAppAuth.batch_get_app_access_mode_by_id(list(app_ids))
    except _POLICY_ERRORS as e:
        raise WebAppAccessUnavailableError from e
    access_modes: dict[str, WebAppAccessMode] = {}
    for app_id, setting in settings.items():
        try:
            access_mode = WebAppAccessMode(setting.access_mode)
        except ValueError:
            logger.warning("Skipping invalid web app access mode %r for app %s", setting.access_mode, app_id)
        else:
            access_modes[app_id] = access_mode
    return access_modes


def batch_get_enterprise_webapp_user_permissions(*, user_id: str, app_ids: Sequence[str]) -> Mapping[str, bool]:
    """Return the SDK permission projection for the requested user and apps or report unavailability."""
    try:
        permissions = EnterpriseService.WebAppAuth.batch_is_user_allowed_to_access_webapps(
            user_id=user_id, app_ids=list(app_ids)
        )
    except (EnterpriseServiceError, httpx.RequestError, json.JSONDecodeError, UnicodeDecodeError) as e:
        raise WebAppAccessUnavailableError from e
    return {app_id: bool(allowed) for app_id, allowed in permissions.items()}
