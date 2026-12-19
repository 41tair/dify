"""App settings for an admitted workspace member and an authorized app."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from enums import WebAppAccessMode
from enums.app import AppMode
from machinery.context import RequestContext
from services.app_site_service import AppSiteChanges, AppSiteService
from services.entities.app_entities import AppFieldChanges, AppRecord, ServiceApiSettings


class ConsoleOnlyAccessModeError(Exception):
    """The requested mode requires selecting members in the console."""


class PublicAccessDisabledError(Exception):
    """The deployment disallows public web apps."""


class SettingsQueries(Protocol):
    def service_api_settings(self, context: RequestContext, app_id: str) -> ServiceApiSettings: ...

    def access_ready(self, context: RequestContext, app_id: str) -> bool: ...

    def agent_role(self, context: RequestContext, app_id: str) -> str | None: ...


class SettingsApps(Protocol):
    def get(self, context: RequestContext, app_id: str) -> AppRecord: ...

    def update_fields(self, context: RequestContext, app_id: str, changes: AppFieldChanges) -> AppRecord: ...

    def set_api_enabled(self, context: RequestContext, app_id: str, enabled: bool) -> AppRecord: ...

    def set_site_enabled(self, context: RequestContext, app_id: str, enabled: bool) -> AppRecord: ...


@dataclass(frozen=True, slots=True)
class WebAppSettings:
    app: AppRecord
    access_ready: bool

    @property
    def enabled(self) -> bool:
        return self.app.enable_site and self.access_ready


class AppSettingsService:
    def __init__(
        self,
        *,
        apps: SettingsApps,
        queries: SettingsQueries,
        sites: AppSiteService,
        write_access_mode: Callable[[str, WebAppAccessMode], None],
        public_access_enabled: Callable[[], bool],
    ) -> None:
        self._apps = apps
        self._queries = queries
        self._sites = sites
        self._write_access_mode = write_access_mode
        self._public_access_enabled = public_access_enabled

    def info(
        self, context: RequestContext, app_id: str, *, changes: AppFieldChanges | None = None
    ) -> tuple[AppRecord, str | None]:
        """Return stored details and the current backing role after any requested edit."""
        app = self._apps.get(context, app_id) if changes is None else self._apps.update_fields(context, app_id, changes)
        role = self._queries.agent_role(context, app_id) if app.mode_compatible_with_agent == AppMode.AGENT else None
        return app, role

    def service_api(self, context: RequestContext, app_id: str, *, enabled: bool | None = None) -> ServiceApiSettings:
        """Apply an explicit toggle before checking effective access against the active publication."""
        if enabled is not None:
            self._apps.set_api_enabled(context, app_id, enabled)
        return self._queries.service_api_settings(context, app_id)

    def webapp(
        self,
        context: RequestContext,
        app_id: str,
        *,
        changes: AppSiteChanges | None = None,
        enabled: bool | None = None,
    ) -> WebAppSettings:
        """Keep site edits committed even if a later enable request lacks a published agent."""
        if changes is not None:
            self._sites.update(context, app_id, changes)
        if enabled is not None:
            self._apps.set_site_enabled(context, app_id, enabled)
        app = self._apps.get(context, app_id)
        ready = app.mode_compatible_with_agent != AppMode.AGENT or self._queries.access_ready(context, app_id)
        return WebAppSettings(app, ready)

    def update_access_mode(self, app_id: str, mode: WebAppAccessMode) -> WebAppAccessMode:
        """For an authorized app, acknowledge a successful policy write without a second Enterprise call."""
        if mode not in (WebAppAccessMode.PUBLIC, WebAppAccessMode.PRIVATE_ALL, WebAppAccessMode.SSO_VERIFIED):
            raise ConsoleOnlyAccessModeError
        if mode == WebAppAccessMode.PUBLIC and not self._public_access_enabled():
            raise PublicAccessDisabledError
        self._write_access_mode(app_id, mode)
        return mode
