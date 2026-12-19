import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from datetime import datetime
from typing import Any

from enums.app import AppMode
from enums.invocation import AppTriggerType
from graphon.enums import WorkflowExecutionStatus
from machinery.context import RequestContext
from services.entities.log_identity import ConsoleLogIdentity
from services.errors.app import ConsoleAppNotFoundError
from services.workflow.entities import TriggerMetadata
from services.workflow_app_log_contracts import (
    WorkflowAppLogItem,
    WorkflowAppLogPage,
    WorkflowAppLogQuery,
    WorkflowLogApp,
    WorkflowLogExportFilters,
    WorkflowLogExportRow,
    WorkflowLogScope,
)


class WorkflowAppLogQueryService:
    def __init__(
        self,
        *,
        logs: WorkflowAppLogQuery,
        get_app: Callable[[RequestContext, str], WorkflowLogApp],
        icon_url: Callable[[str, str], str],
    ) -> None:
        self._logs = logs
        self._get_app = get_app
        self._icon_url = icon_url

    def get_log_scope(self, context: RequestContext, app_id: str) -> WorkflowLogScope:
        """Hide missing, unavailable and non-Workflow targets behind the same Console log error.

        Resolve the mode and name together before parsing filters or checking the export plan.
        The Service API uses its separate token admission and does not call this method.
        """
        try:
            app = self._get_app(context, app_id)
        except ConsoleAppNotFoundError as exc:
            raise ConsoleAppNotFoundError("Workflow app not found.") from exc
        if app.mode != AppMode.WORKFLOW:
            raise ConsoleAppNotFoundError("Workflow app not found.")
        return WorkflowLogScope(tenant_id=context.active_workspace_id, app_id=app.id, app_name=app.name)

    def count_log_export_rows(self, *, scope: WorkflowLogScope, filters: WorkflowLogExportFilters) -> int | None:
        """Preview one row per live run in the admitted app, or return None on timeout."""
        return self._logs.count_log_export_rows(scope=scope, filters=filters)

    def iter_log_export_rows(
        self, *, scope: WorkflowLogScope, filters: WorkflowLogExportFilters
    ) -> Iterable[WorkflowLogExportRow]:
        """Read CSV rows from the admitted app's runs using the preview filters."""
        return self._logs.iter_log_export_rows(scope=scope, filters=filters)

    def search_log_identities(self, *, scope: WorkflowLogScope, keyword: str) -> tuple[ConsoleLogIdentity, ...]:
        """Search the admitted app's live Logs identities using a validated nonblank keyword."""
        return self._logs.search_log_identities(scope=scope, keyword=keyword)

    def list_logs(
        self,
        *,
        tenant_id: str,
        app_id: str,
        keyword: str | None = None,
        status: WorkflowExecutionStatus | None = None,
        created_at_before: datetime | None = None,
        created_at_after: datetime | None = None,
        page: int = 1,
        limit: int = 20,
        detail: bool = False,
        created_by_end_user_session_id: str | None = None,
        created_by_account: str | None = None,
        end_user_ids: tuple[str, ...] = (),
        account_ids: tuple[str, ...] = (),
    ) -> WorkflowAppLogPage:
        result = self._logs.get_paginated(
            tenant_id=tenant_id,
            app_id=app_id,
            keyword=keyword,
            status=status,
            created_at_before=created_at_before,
            created_at_after=created_at_after,
            page=page,
            limit=limit,
            detail=detail,
            created_by_end_user_session_id=created_by_end_user_session_id,
            created_by_account=created_by_account,
            end_user_ids=end_user_ids,
            account_ids=account_ids,
        )

        return WorkflowAppLogPage(
            page=result.page,
            limit=result.limit,
            total=result.total,
            has_more=result.has_more,
            data=tuple(self._resolve_details(tenant_id=tenant_id, item=item) for item in result.data),
        )

    def _resolve_details(
        self,
        *,
        tenant_id: str,
        item: WorkflowAppLogItem,
    ) -> WorkflowAppLogItem:
        if item.details is None:
            return item

        return replace(
            item,
            details={
                "trigger_metadata": self._resolve_trigger_metadata(
                    tenant_id,
                    item.details.get("trigger_metadata"),
                )
            },
        )

    def _resolve_trigger_metadata(
        self,
        tenant_id: str,
        value: str | Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        metadata = self._safe_json_loads(value)
        if not metadata:
            return {}

        trigger_metadata = TriggerMetadata.model_validate(metadata)
        metadata = dict(metadata)
        if trigger_metadata.type == AppTriggerType.TRIGGER_PLUGIN:
            icon = metadata.get("icon_filename")
            icon_dark = metadata.get("icon_dark_filename")
            metadata["icon"] = self._icon_url(tenant_id, icon) if icon else None
            metadata["icon_dark"] = self._icon_url(tenant_id, icon_dark) if icon_dark else None
        return metadata

    @staticmethod
    def _safe_json_loads(value: Any) -> Any:
        if not value:
            return None
        if isinstance(value, str):
            try:
                return json.loads(value)
            except (ValueError, RecursionError):
                return None
        return value
