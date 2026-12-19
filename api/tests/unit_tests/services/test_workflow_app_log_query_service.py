import json
from collections.abc import Mapping
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from enums.invocation import AppTriggerType
from services.workflow_app_log_contracts import WorkflowAppLogItem, WorkflowAppLogPage, WorkflowAppLogQuery
from services.workflow_app_log_query_service import WorkflowAppLogQueryService


def _service_with_metadata(
    value: str | Mapping[str, object] | None,
    *,
    detail: bool = True,
) -> WorkflowAppLogQueryService:
    logs = MagicMock(spec=WorkflowAppLogQuery)
    logs.get_paginated.return_value = WorkflowAppLogPage(
        page=1,
        limit=20,
        total=1,
        has_more=False,
        data=(
            WorkflowAppLogItem(
                id="log-1",
                workflow_run=None,
                details={"trigger_metadata": value} if detail else None,
                created_from="web-app",
                created_by_role="account",
                created_by_account=None,
                created_by_end_user=None,
                created_at=datetime(2026, 1, 1, tzinfo=UTC),
            ),
        ),
    )

    def icon(tenant_id: str, filename: str) -> str:
        assert tenant_id == "tenant-1"
        return f"https://cdn/{filename}"

    return WorkflowAppLogQueryService(
        logs=logs, get_app=MagicMock(side_effect=AssertionError("scope already admitted")), icon_url=icon
    )


def test_list_logs_preserves_missing_workflow_run_and_resolves_empty_metadata() -> None:
    service = _service_with_metadata(None)

    result = service.list_logs(tenant_id="tenant-1", app_id="app-1", detail=True)

    assert result.data[0].details == {"trigger_metadata": {}}
    assert result.data[0].workflow_run is None


def test_list_logs_enriches_plugin_icons() -> None:
    metadata = {
        "type": AppTriggerType.TRIGGER_PLUGIN.value,
        "icon_filename": "light.png",
        "icon_dark_filename": "dark.png",
    }
    service = _service_with_metadata(json.dumps(metadata))

    result = service.list_logs(tenant_id="tenant-1", app_id="app-1", detail=True)

    details = result.data[0].details
    assert details is not None
    trigger_metadata = details["trigger_metadata"]
    assert trigger_metadata["icon"] == "https://cdn/light.png"
    assert trigger_metadata["icon_dark"] == "https://cdn/dark.png"


def test_list_logs_does_not_fetch_icons_for_non_plugin_metadata() -> None:
    service = _service_with_metadata(json.dumps({"type": AppTriggerType.TRIGGER_WEBHOOK.value}))

    result = service.list_logs(tenant_id="tenant-1", app_id="app-1", detail=True)
    assert result.data[0].details == {"trigger_metadata": {"type": AppTriggerType.TRIGGER_WEBHOOK.value}}


def test_list_logs_does_not_resolve_metadata_without_detail() -> None:
    service = _service_with_metadata("not-json", detail=False)

    result = service.list_logs(tenant_id="tenant-1", app_id="app-1")

    assert result.data[0].details is None


@pytest.mark.parametrize("value", ["", "not-json", None])
def test_missing_or_malformed_trigger_is_empty(value: str | None) -> None:
    page = _service_with_metadata(value).list_logs(tenant_id="tenant-1", app_id="app-1", detail=True)
    assert page.data[0].details == {"trigger_metadata": {}}


def test_mapped_plugin_metadata_does_not_mutate_the_stored_snapshot() -> None:
    metadata = {"type": AppTriggerType.TRIGGER_PLUGIN.value, "icon_filename": "light.png"}
    page = _service_with_metadata(metadata).list_logs(tenant_id="tenant-1", app_id="app-1", detail=True)
    assert page.data[0].details == {
        "trigger_metadata": {**metadata, "icon": "https://cdn/light.png", "icon_dark": None}
    }
    assert "icon" not in metadata
    assert "icon_dark" not in metadata
