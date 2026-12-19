from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from inspect import unwrap
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask
from sqlalchemy import select
from sqlalchemy.orm import Session
from werkzeug.exceptions import BadRequest, Conflict, Forbidden, NotFound

import extensions.application_services.file_scans as composition
from controllers.common.rbac import RBAC_CHECKS_ATTR, RBACCheck, RBACPermission, Workspace
from controllers.console.file_scan import (
    DatasetFileScanPolicyApi,
    FileScanPolicyPayload,
    FileScanProviderApi,
    FileScanProviderCreatePayload,
    FileScanProvidersApi,
    FileScanProviderTestApi,
    FileScanProviderTypesApi,
    FileScanProviderUpdatePayload,
    KnowledgeFSFileScanPolicyApi,
)
from extensions.ext_application_services import ApplicationServices
from machinery.context import RequestContext
from models.file_scan import FileScanFallbackAction, FileScanPolicy, FileScanProvider
from services.file_scan import (
    FileScanProviderInUseError,
    FileScanProviderNotFoundError,
    FileScanValidationError,
)
from services.file_scan.provider_service import FileScanProviderTypeView, FileScanProviderView
from services.knowledge_fs.operations import KnowledgeFSProductPermission
from services.knowledge_fs.product_service import KnowledgeFSProductNotFoundError
from tests.helpers.unit.config_override import apply_config_overrides
from tests.helpers.unit.model_factories import make_dataset

TENANT_ID = "tenant-123"
ACCOUNT_ID = "account-123"
PROVIDER_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
DATASET_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
SPACE_ID = "33333333-3333-4333-8333-333333333333"


_VIEW = FileScanProviderView(
    id=str(PROVIDER_ID),
    name="Company scanner",
    provider_type="scanii",
    config={"region": "eu1"},
    credentials_set={"api_key": True, "api_secret": True},
    status="active",
    last_error=None,
    last_tested_at=datetime(2026, 11, 11, 12, 0, tzinfo=UTC),
    created_at=datetime(2026, 11, 10, 12, 0, tzinfo=UTC),
    policy_count=2,
)


@dataclass(frozen=True, kw_only=True)
class _Features:
    enabled: bool


class _ControlPlane:
    """Records authorization requests and raises ``error`` when a test sets it."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.error: Exception | None = None

    def authorize_space(
        self, *, tenant_id: str, account_id: str, control_space_id: str, permission: KnowledgeFSProductPermission
    ) -> None:
        self.calls.append(
            {
                "tenant_id": tenant_id,
                "account_id": account_id,
                "control_space_id": control_space_id,
                "permission": permission,
            }
        )
        if self.error is not None:
            raise self.error


@dataclass
class _Runtime:
    control_plane: _ControlPlane = field(default_factory=_ControlPlane)


@pytest.fixture(autouse=True)
def _enabled(monkeypatch: pytest.MonkeyPatch, app: Flask, application_service_graph: ApplicationServices) -> None:
    monkeypatch.setitem(app.extensions, "application_services", application_service_graph)
    apply_config_overrides(monkeypatch, FILE_SCAN_ENABLED=True)


@pytest.fixture
def request_context() -> RequestContext:
    return RequestContext(request_id="request-1", trace_id=None, account_id=ACCOUNT_ID, active_workspace_id=TENANT_ID)


@pytest.fixture
def providers(app: Flask, application_service_graph: ApplicationServices, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    scans = application_service_graph.file_scans
    providers = MagicMock(spec=scans.providers)
    services = replace(application_service_graph, file_scans=replace(scans, providers=providers))
    monkeypatch.setitem(app.extensions, "application_services", services)
    return providers


def test_every_route_is_hidden_while_the_deployment_switch_is_off(
    monkeypatch: pytest.MonkeyPatch, request_context: RequestContext, providers: MagicMock
) -> None:
    apply_config_overrides(monkeypatch, FILE_SCAN_ENABLED=False)

    calls: list[Callable[[], object]] = [
        lambda: unwrap(FileScanProviderTypesApi().get)(FileScanProviderTypesApi(), request_context),
        lambda: unwrap(FileScanProvidersApi().get)(FileScanProvidersApi(), request_context),
        lambda: unwrap(FileScanProviderApi().delete)(FileScanProviderApi(), request_context, PROVIDER_ID),
        lambda: unwrap(FileScanProviderTestApi().post)(FileScanProviderTestApi(), request_context, PROVIDER_ID),
        lambda: unwrap(DatasetFileScanPolicyApi().get)(DatasetFileScanPolicyApi(), request_context, DATASET_ID),
        lambda: unwrap(KnowledgeFSFileScanPolicyApi().get)(KnowledgeFSFileScanPolicyApi(), request_context, SPACE_ID),
    ]
    for call in calls:
        with pytest.raises(NotFound):
            call()
    assert providers.mock_calls == []


def _declared_rbac_checks(view: object) -> list[RBACCheck]:
    checks: list[RBACCheck] = []
    current: object | None = view
    while current is not None:
        for check in vars(current).get(RBAC_CHECKS_ATTR) or ():
            if check not in checks:
                checks.append(check)
        current = vars(current).get("__wrapped__")
    return checks


@pytest.mark.parametrize(
    ("resource", "method"),
    [
        (FileScanProvidersApi, "post"),
        (FileScanProviderApi, "patch"),
        (FileScanProviderApi, "delete"),
        (FileScanProviderTestApi, "post"),
    ],
)
def test_managing_a_scanner_requires_the_credential_permission_under_rbac(resource: type, method: str) -> None:
    # Roles are skipped when RBAC is on, so a route without an RBAC check admits every member.
    checks = _declared_rbac_checks(vars(resource)[method])

    assert [(check.scene, type(check.locator)) for check in checks] == [(RBACPermission.CREDENTIAL_MANAGE, Workspace)]


def test_provider_types_report_availability(request_context: RequestContext, providers: MagicMock) -> None:
    providers.provider_types.return_value = [
        FileScanProviderTypeView(provider_type="api", available=True, credential_fields=("api_key",)),
        FileScanProviderTypeView(provider_type="scanii", available=True, credential_fields=("api_key", "api_secret")),
    ]

    response = unwrap(FileScanProviderTypesApi().get)(FileScanProviderTypesApi(), request_context)

    assert response == {
        "data": [
            {"provider_type": "api", "available": True, "credential_fields": ["api_key"]},
            {"provider_type": "scanii", "available": True, "credential_fields": ["api_key", "api_secret"]},
        ]
    }


def test_provider_list_and_create_never_return_secrets(request_context: RequestContext, providers: MagicMock) -> None:
    providers.list.return_value = [_VIEW]
    providers.create.return_value = replace(_VIEW, policy_count=0)

    listed = unwrap(FileScanProvidersApi().get)(FileScanProvidersApi(), request_context)
    payload = FileScanProviderCreatePayload(
        name="Company scanner",
        provider_type="scanii",
        config={"region": "eu1"},
        credentials={"api_key": "key", "api_secret": "top-secret"},
    )
    created = unwrap(FileScanProvidersApi().post)(FileScanProvidersApi(), payload, request_context)

    expected = {
        "id": str(PROVIDER_ID),
        "name": "Company scanner",
        "provider_type": "scanii",
        "config": {"region": "eu1"},
        "credentials_set": {"api_key": True, "api_secret": True},
        "status": "active",
        "last_error": None,
        "last_tested_at": int(datetime(2026, 11, 11, 12, 0, tzinfo=UTC).timestamp()),
        "created_at": int(datetime(2026, 11, 10, 12, 0, tzinfo=UTC).timestamp()),
        "policy_count": 2,
    }
    assert listed == {"data": [expected]}
    assert created == (expected | {"policy_count": 0}, 201)
    assert "top-secret" not in repr(created)
    providers.list.assert_called_once_with(tenant_id=TENANT_ID)
    providers.create.assert_called_once_with(
        tenant_id=TENANT_ID,
        account_id=ACCOUNT_ID,
        name="Company scanner",
        provider_type="scanii",
        config={"region": "eu1"},
        credentials={"api_key": "key", "api_secret": "top-secret"},
    )


def test_provider_errors_keep_their_readable_message(request_context: RequestContext, providers: MagicMock) -> None:
    service = providers
    service.create.side_effect = FileScanValidationError("The scanner check failed (auth): HTTP 401")
    payload = FileScanProviderCreatePayload(name="X", provider_type="cloudmersive", credentials={"api_key": "bad"})
    with pytest.raises(BadRequest, match="The scanner check failed"):
        unwrap(FileScanProvidersApi().post)(FileScanProvidersApi(), payload, request_context)

    service.update.side_effect = FileScanProviderNotFoundError()
    with pytest.raises(NotFound):
        unwrap(FileScanProviderApi().patch)(
            FileScanProviderApi(), FileScanProviderUpdatePayload(name="Y"), request_context, PROVIDER_ID
        )

    service.delete.side_effect = FileScanProviderInUseError("This scanner is selected by at least one knowledge base.")
    with pytest.raises(Conflict, match="selected by at least one"):
        unwrap(FileScanProviderApi().delete)(FileScanProviderApi(), request_context, PROVIDER_ID)

    service.test.return_value = replace(_VIEW, status="error", last_error="HTTP 401")
    tested = unwrap(FileScanProviderTestApi().post)(FileScanProviderTestApi(), request_context, PROVIDER_ID)
    assert isinstance(tested, dict)
    assert (tested["status"], tested["last_error"]) == ("error", "HTTP 401")


def test_dataset_policy_is_read_and_written_for_the_dataset_scope(
    request_context: RequestContext, sqlite_session: Session
) -> None:
    """The composed store persists both the scope and the account with no request-local service."""
    provider = FileScanProvider(tenant_id=TENANT_ID, name="Scanner", provider_type="scanii")
    provider.id = str(PROVIDER_ID)
    sqlite_session.add_all([provider, make_dataset(dataset_id=str(DATASET_ID), tenant_id=TENANT_ID)])
    sqlite_session.commit()
    api = DatasetFileScanPolicyApi()
    payload = FileScanPolicyPayload(
        enabled=True, provider_id=str(PROVIDER_ID), on_unavailable=FileScanFallbackAction.ALLOW
    )
    written = unwrap(api.put)(api, payload, request_context, DATASET_ID)
    read = unwrap(api.get)(api, request_context, DATASET_ID)
    assert (
        read
        == written
        == {
            "enabled": True,
            "provider_id": str(PROVIDER_ID),
            "on_unavailable": "allow",
            "on_unscannable": "block",
        }
    )
    row = sqlite_session.scalars(select(FileScanPolicy)).one()
    assert (row.tenant_id, row.scope_type, row.scope_id, row.updated_by) == (
        TENANT_ID,
        "dataset",
        str(DATASET_ID),
        ACCOUNT_ID,
    )


def test_policy_validation_error_is_a_bad_request(request_context: RequestContext, sqlite_session: Session) -> None:
    """A missing provider for an enabled policy fails before any write."""
    sqlite_session.add(make_dataset(dataset_id=str(DATASET_ID), tenant_id=TENANT_ID))
    sqlite_session.commit()
    api = DatasetFileScanPolicyApi()
    with pytest.raises(BadRequest, match="Choose a scanner"):
        unwrap(api.put)(api, FileScanPolicyPayload(enabled=True), request_context, DATASET_ID)
    assert sqlite_session.scalar(select(FileScanPolicy)) is None


def test_dataset_scope_rejects_a_dataset_the_workspace_does_not_own(
    request_context: RequestContext, sqlite_session: Session
) -> None:
    """Both routes hide foreign scopes before reading or validating scanner settings."""
    sqlite_session.add(make_dataset(dataset_id=str(DATASET_ID), tenant_id="other-tenant"))
    sqlite_session.commit()
    api = DatasetFileScanPolicyApi()
    with pytest.raises(NotFound):
        unwrap(api.get)(api, request_context, DATASET_ID)
    with pytest.raises(NotFound):
        unwrap(api.put)(api, FileScanPolicyPayload(enabled=True), request_context, DATASET_ID)


def test_knowledge_fs_policy_uses_the_space_permissions(request_context: RequestContext) -> None:
    runtime = _Runtime()
    with (
        patch.object(composition, "get_knowledge_fs_features", return_value=_Features(enabled=True)),
        patch.object(composition, "get_knowledge_fs_runtime", return_value=runtime),
    ):
        read = unwrap(KnowledgeFSFileScanPolicyApi().get)(KnowledgeFSFileScanPolicyApi(), request_context, SPACE_ID)
        unwrap(KnowledgeFSFileScanPolicyApi().put)(
            KnowledgeFSFileScanPolicyApi(), FileScanPolicyPayload(enabled=False), request_context, SPACE_ID
        )

        assert [call["permission"] for call in runtime.control_plane.calls] == [
            KnowledgeFSProductPermission.READ,
            KnowledgeFSProductPermission.EDIT,
        ]
        assert runtime.control_plane.calls[-1] == {
            "tenant_id": TENANT_ID,
            "account_id": ACCOUNT_ID,
            "control_space_id": SPACE_ID,
            "permission": KnowledgeFSProductPermission.EDIT,
        }
        assert read == {"enabled": False, "provider_id": None, "on_unavailable": "block", "on_unscannable": "block"}
        with pytest.raises(BadRequest, match="Choose a scanner"):
            unwrap(KnowledgeFSFileScanPolicyApi().put)(
                KnowledgeFSFileScanPolicyApi(), FileScanPolicyPayload(enabled=True), request_context, SPACE_ID
            )

        runtime.control_plane.error = PermissionError()
        with pytest.raises(Forbidden):
            unwrap(KnowledgeFSFileScanPolicyApi().put)(
                KnowledgeFSFileScanPolicyApi(), FileScanPolicyPayload(enabled=False), request_context, SPACE_ID
            )
        runtime.control_plane.error = KnowledgeFSProductNotFoundError()
        with pytest.raises(NotFound):
            unwrap(KnowledgeFSFileScanPolicyApi().get)(KnowledgeFSFileScanPolicyApi(), request_context, SPACE_ID)

    with patch.object(composition, "get_knowledge_fs_features", return_value=_Features(enabled=False)):
        with pytest.raises(NotFound):
            unwrap(KnowledgeFSFileScanPolicyApi().get)(KnowledgeFSFileScanPolicyApi(), request_context, SPACE_ID)
