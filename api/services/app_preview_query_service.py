"""Read-only app previews, independent of trial execution and account quotas."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Protocol

from services.agent.agent_config_contracts import AgentConfigSelection, AgentConfigServiceError, AgentConfigVersionKind
from services.app.definition_contracts import AppDefinitionUnavailableError, AppSiteConfiguration

if TYPE_CHECKING:
    from services.agent.app_composer_store import AgentComposerState


@dataclass(frozen=True, slots=True)
class AppPreviewRef:
    app_id: str
    tenant_id: str


@dataclass(frozen=True, slots=True)
class AppPreviewSite:
    configuration: AppSiteConfiguration
    owner_status: str | None


@dataclass(frozen=True, slots=True)
class AppPreviewDataset:
    id: str
    name: str
    description: str | None
    permission: str | None
    data_source_type: str | None
    indexing_technique: str | None
    created_by: str | None
    created_at: datetime | None


class AppPreviewQuery(Protocol):
    def get_agent_composer(self, *, app: AppPreviewRef) -> AgentComposerState | None:
        """Read the admitted App's detached published state, or None if unavailable."""
        ...

    def get_app(self, *, app_id: str) -> AppPreviewRef | None: ...

    def get_site(self, *, app: AppPreviewRef) -> AppPreviewSite | None: ...

    def get_datasets(self, *, app: AppPreviewRef, ids: Sequence[str]) -> tuple[AppPreviewDataset, ...] | None: ...


class AppPreviewUnavailableError(LookupError):
    """The app is not in the preview catalog or is no longer available."""


class AppPreviewSiteUnavailableError(LookupError):
    """The admitted app no longer has an available site."""


class AppPreviewOwnerUnavailableError(LookupError):
    """The site owner is missing or archived."""


class AppPreviewQueryService:
    def __init__(
        self,
        *,
        apps: AppPreviewQuery,
        is_previewable: Callable[[str], bool],
        redact_agent_composer: Callable[[AgentComposerState], AgentComposerState],
    ) -> None:
        """Use the catalog, detached queries, and the Agent Composer preview redactor."""
        self._apps = apps
        self._is_previewable = is_previewable
        self._redact_agent_composer = redact_agent_composer

    def get_agent_composer(self, *, app: AppPreviewRef) -> AgentComposerState:
        """Redact detached state for an admitted App or report an unavailable preview."""
        state = self._apps.get_agent_composer(app=app)
        if state is None:
            raise AppDefinitionUnavailableError("Agent preview is unavailable")
        try:
            return self._redact_agent_composer(state)
        except ValueError as exc:
            raise AppDefinitionUnavailableError("Agent preview is unavailable") from exc

    def get_agent_config_selection(self, *, app: AppPreviewRef, version_id: str | None) -> AgentConfigSelection:
        """Pin trial assets to the admitted App's current published snapshot without using the viewer's account."""
        state = self.get_agent_composer(app=app)
        snapshot = state.active_config_snapshot
        if snapshot is None or (version_id is not None and version_id != snapshot.id):
            raise AgentConfigServiceError(
                "config_version_not_found", "published template version is unavailable", status_code=404
            )
        return AgentConfigSelection(
            tenant_id=app.tenant_id,
            agent_id=state.agent.id,
            account_id=None,
            version_id=snapshot.id,
            version_kind=AgentConfigVersionKind.SNAPSHOT,
        )

    def get_access(self, *, app_id: str) -> AppPreviewRef:
        # Catalog membership can involve remote I/O. Resolve it before opening
        # the app query session, without imposing trial execution admission.
        if not self._is_previewable(app_id):
            raise AppPreviewUnavailableError(f"App {app_id} is not available for preview")
        app = self._apps.get_app(app_id=app_id)
        if app is None:
            raise AppPreviewUnavailableError(f"App {app_id} is not available for preview")
        return app

    def get_site(self, *, app: AppPreviewRef) -> AppSiteConfiguration:
        site = self._apps.get_site(app=app)
        if site is None:
            raise AppPreviewSiteUnavailableError(f"Site for app {app.app_id} is unavailable")
        if site.owner_status is None or site.owner_status == "archive":
            raise AppPreviewOwnerUnavailableError(f"Owner of app {app.app_id} is unavailable")
        return site.configuration

    def get_datasets(self, *, app: AppPreviewRef, ids: Sequence[str]) -> tuple[AppPreviewDataset, ...]:
        datasets = self._apps.get_datasets(app=app, ids=ids)
        if datasets is None:
            raise AppPreviewUnavailableError(f"App {app.app_id} is no longer available in tenant {app.tenant_id}")
        return datasets
