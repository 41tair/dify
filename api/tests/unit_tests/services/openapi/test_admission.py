"""Verify resource admission against the app domain reader without any database or transport."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Never

import pytest

from services.app.service_api_contracts import ServiceApiAppRecord
from services.errors.app import ConsoleAppNotFoundError
from services.errors.workspace import WorkspaceNotFoundError
from services.openapi.admission import OpenApiAdmission
from services.workspace.contracts import WorkspaceSnapshot

_APP = "00000000-0000-0000-0000-000000000010"
_WORKSPACE = "00000000-0000-0000-0000-000000000011"
_RECORD = ServiceApiAppRecord(_APP, _WORKSPACE, "workflow", "normal", True, "normal")


@dataclass
class _Apps:
    result: ServiceApiAppRecord | None
    reads: list[tuple[str, str | None]] = field(default_factory=list)

    def get_service_api_record(self, app_id: str, *, tenant_id: str | None = None) -> ServiceApiAppRecord | None:
        self.reads.append((app_id, tenant_id))
        return self.result


def _unexpected_read(_workspace_id: str) -> Never:
    raise AssertionError("unexpected workspace lookup")


@pytest.mark.parametrize(
    "row",
    [
        None,
        _RECORD._replace(status="archived"),
        _RECORD._replace(enable_api=False),
        _RECORD._replace(tenant_id="foreign"),
        _RECORD._replace(app_id="foreign"),
    ],
)
# spec: openapi-auth/app-outside-the-bindings-or-not-runnable
def test_resource_token_rechecks_the_admitted_owner_and_api(row: ServiceApiAppRecord | None) -> None:
    apps = _Apps(row)
    with pytest.raises(ConsoleAppNotFoundError):
        OpenApiAdmission(apps, _unexpected_read).app(_APP, tenant_id=_WORKSPACE)
    assert apps.reads == [(_APP, _WORKSPACE)]


def test_account_route_can_read_an_app_with_api_disabled_before_applying_its_own_policy() -> None:
    apps = _Apps(_RECORD._replace(enable_api=False))
    result = OpenApiAdmission(apps, _unexpected_read).app(_APP.replace("-", ""))
    assert not result.enable_api
    assert apps.reads == [(_APP, None)]


def test_invalid_path_selectors_fail_before_any_read() -> None:
    apps = _Apps(None)
    admission = OpenApiAdmission(apps, _unexpected_read)
    with pytest.raises(ConsoleAppNotFoundError):
        admission.app("invalid")
    with pytest.raises(WorkspaceNotFoundError):
        admission.requested_workspace("invalid")
    assert apps.reads == []


# spec: openapi-auth/bound-workspace-unavailable
def test_workspace_selector_preserves_its_spelling_and_hides_archived_rows() -> None:
    key = _WORKSPACE.replace("-", "")

    def archived(workspace_id: str) -> WorkspaceSnapshot:
        assert workspace_id == key
        return WorkspaceSnapshot(_WORKSPACE, "workspace", "archive", datetime(2026, 1, 1))

    with pytest.raises(WorkspaceNotFoundError):
        OpenApiAdmission(_Apps(None), archived).requested_workspace(key)
