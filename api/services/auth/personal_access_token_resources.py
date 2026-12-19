"""Use the existing Console candidate lists with their workspace access checks and selection filters."""

from collections.abc import Sequence

from machinery.context import RequestContext
from services.app.console_service import ConsoleAppService
from services.auth.personal_access_token_contracts import PersonalAccessTokenResourceView
from services.entities.app_entities import AppListParams
from services.knowledge.datasets.application import DatasetApplicationService, DatasetListFilter


class ConsolePersonalAccessTokenResources:
    def __init__(self, *, apps: ConsoleAppService, datasets: DatasetApplicationService) -> None:
        """Bind both resource lists without loading candidates or making any permission decisions."""
        self._apps = apps
        self._datasets = datasets

    def fetch_page(
        self,
        context: RequestContext,
        workspace_name: str,
        kind: str,
        keyword: str | None,
        page: int,
        ids: Sequence[str] | None,
    ) -> tuple[tuple[PersonalAccessTokenResourceView, ...], bool]:
        """Read one page for a verified membership. Missing filters allow all visible candidates.

        Configuration visibility is independent of API enablement. Keep the latter as a
        separate fact for bearer authorization. Propagate list failures unchanged.
        """

        def candidate(
            resource_id: str, name: str, maintainer: str | None, enabled: bool
        ) -> PersonalAccessTokenResourceView:
            return PersonalAccessTokenResourceView(
                resource_type=kind,
                resource_id=resource_id,
                workspace_id=context.active_workspace_id,
                workspace_name=workspace_name,
                display_name=name,
                available=True,
                reason=None,
                maintainer=maintainer,
                api_enabled=enabled,
                display_name_snapshot=name,
                workspace_name_snapshot=workspace_name,
            )

        if kind == "app":
            apps = self._apps.list_apps(
                context,
                AppListParams(
                    page=page,
                    limit=100,
                    name=keyword,
                    status="normal",
                    for_selection=True,
                    resource_ids=list(ids) if ids is not None else None,
                ),
            )
            return tuple(candidate(r.id, r.name, r.maintainer, r.enable_api) for r in apps.data), apps.has_more

        datasets = self._datasets.list_accessible_datasets(
            context,
            DatasetListFilter(
                page=page,
                limit=100,
                keyword=keyword,
                for_selection=True,
                ids=tuple(ids) if ids is not None else (),
            ),
        )
        return tuple(
            candidate(r["id"], r["name"], r["maintainer"], r["enable_api"]) for r in datasets["data"]
        ), datasets["has_more"]
