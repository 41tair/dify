"""Transport models and error translations shared by the per-mode settings routes."""

from __future__ import annotations

from dataclasses import asdict
from enum import StrEnum
from typing import Final, cast

from pydantic import BaseModel
from werkzeug.exceptions import NotFound

from controllers.common.app_urls import app_base_url, service_api_base_url
from controllers.openapi._errors import (
    WebAppAccessModeConsoleOnly,
    WebAppAccessUnavailable,
    WebAppPublicAccessDisabled,
)
from controllers.openapi._models import AppInfoPatch, WebAppAccess, WebAppAccessPayload, WebAppPatch, WebAppToken
from enums.app import AppMode
from extensions.ext_application_services import application_services
from machinery.context import RequestContext
from services.agent.agent_app_contracts import AgentAppAccessNotReadyError, AgentAppNameConflictError
from services.agent.errors import AgentAccessNotReadyError, AgentNameConflictError
from services.app.settings import ConsoleOnlyAccessModeError, PublicAccessDisabledError
from services.app_site_service import AppSiteAppNotFoundError, AppSiteChanges, AppSiteNotFoundError
from services.entities.app_entities import AppFieldChanges
from services.errors.app import ConsoleAppNotFoundError
from services.webapp_access_query_service import WebAppAccessUnavailableError

REGULAR_MODES: Final = (
    AppMode.WORKFLOW,
    AppMode.ADVANCED_CHAT,
    AppMode.CHAT,
    AppMode.AGENT_CHAT,
    AppMode.COMPLETION,
)


class WebAppPath(StrEnum):
    """The web app's URL segment and the app modes served under it, as the console builds the share link."""

    modes: frozenset[AppMode]

    CHAT = "chat", (AppMode.CHAT, AppMode.ADVANCED_CHAT, AppMode.AGENT_CHAT)
    COMPLETION = "completion", (AppMode.COMPLETION,)
    WORKFLOW = "workflow", (AppMode.WORKFLOW,)
    AGENT = "agent", (AppMode.AGENT,)

    def __new__(cls, segment: str, modes: tuple[AppMode, ...]) -> WebAppPath:
        member = str.__new__(cls, segment)
        member._value_ = segment
        member.modes = frozenset(modes)
        return member

    @classmethod
    def of(cls, mode: str) -> WebAppPath:
        for path in cls:
            if mode in path.modes:
                return path
        raise ValueError(f"No web app path for app mode {mode!r}")

    def url(self, base_url: str, code: str | None) -> str | None:
        return f"{base_url}/{self}/{code}" if code else None


def app_info[T: BaseModel](ctx: RequestContext, app_id: str, model: type[T], *, patch: AppInfoPatch | None = None) -> T:
    changes = None if patch is None else cast(AppFieldChanges, patch.model_dump(exclude_unset=True, exclude_none=True))
    try:
        app, role = application_services().app_settings.info(ctx, app_id, changes=changes)
    except ConsoleAppNotFoundError as error:
        raise NotFound(str(error)) from error
    except AgentAppNameConflictError as error:
        raise AgentNameConflictError from error
    return model.model_validate({**asdict(app), "role": role})


def service_api[T: BaseModel](ctx: RequestContext, app_id: str, model: type[T], *, enabled: bool | None = None) -> T:
    try:
        state = application_services().app_settings.service_api(ctx, app_id, enabled=enabled)
    except ConsoleAppNotFoundError as error:
        raise NotFound(str(error)) from error
    except AgentAppAccessNotReadyError as error:
        raise AgentAccessNotReadyError from error
    return model.model_validate(
        {
            "enabled": state.enabled,
            "base_url": service_api_base_url(),
            "access_ready": state.access_ready,
            "api_rpm": state.api_rpm,
            "api_rph": state.api_rph,
        }
    )


def webapp[T: BaseModel](ctx: RequestContext, app_id: str, model: type[T], *, patch: WebAppPatch | None = None) -> T:
    fields = patch.model_dump(exclude={"enabled"}, exclude_unset=True, exclude_none=True) if patch else {}
    try:
        result = application_services().app_settings.webapp(
            ctx, app_id, changes=AppSiteChanges(**fields) if fields else None, enabled=patch.enabled if patch else None
        )
    except (AppSiteNotFoundError, AppSiteAppNotFoundError, ConsoleAppNotFoundError) as error:
        raise NotFound(str(error)) from error
    except AgentAppAccessNotReadyError as error:
        raise AgentAccessNotReadyError from error
    site = result.app.site or {}
    base_url = app_base_url()
    return model.model_validate(
        {
            **site,
            "enabled": result.enabled,
            "access_ready": result.access_ready,
            "access_token": site.get("code"),
            "app_base_url": base_url,
            "url": WebAppPath.of(result.app.mode_compatible_with_agent).url(base_url, site.get("code")),
        }
    )


def reset_webapp(ctx: RequestContext, app_id: str) -> WebAppToken:
    try:
        site = application_services().app_sites.reset_access_token(ctx, app_id)
    except (AppSiteNotFoundError, AppSiteAppNotFoundError) as error:
        raise NotFound(str(error)) from error
    base_url = app_base_url()
    return WebAppToken(
        access_token=site.code, app_base_url=base_url, url=WebAppPath.of(site.app_mode).url(base_url, site.code)
    )


def webapp_access(app_id: str) -> WebAppAccess:
    try:
        access_mode = application_services().webapp_access.get_configured_access_mode(app_id=app_id)
    except WebAppAccessUnavailableError as error:
        raise WebAppAccessUnavailable() from error
    return WebAppAccess(access_mode=access_mode)


def update_webapp_access(app_id: str, body: WebAppAccessPayload) -> WebAppAccess:
    try:
        mode = application_services().app_settings.update_access_mode(app_id, body.access_mode)
    except ConsoleOnlyAccessModeError as error:
        raise WebAppAccessModeConsoleOnly() from error
    except PublicAccessDisabledError as error:
        raise WebAppPublicAccessDisabled() from error
    except WebAppAccessUnavailableError as error:
        raise WebAppAccessUnavailable() from error
    return WebAppAccess(access_mode=mode)
