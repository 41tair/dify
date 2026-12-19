"""Integration tests for ModelConfigResource permission verification."""

import uuid
from unittest import mock

import pytest
from flask.testing import FlaskClient

from machinery.context import AppRequestContext
from models.account import Account, Tenant, TenantAccountRole
from services.app.console_admission import ConsoleAppAdmission
from services.app.model_config import AppModelConfigService


class TestModelConfigResourcePermissions:
    """Verify legacy role admission through Console middleware."""

    @pytest.mark.parametrize(
        ("role", "status"),
        [
            (TenantAccountRole.OWNER, 200),
            (TenantAccountRole.ADMIN, 200),
            (TenantAccountRole.EDITOR, 200),
            (TenantAccountRole.NORMAL, 403),
            (TenantAccountRole.DATASET_OPERATOR, 403),
        ],
    )
    def test_post_with_owner_role_succeeds(
        self,
        test_client: FlaskClient,
        auth_header,
        monkeypatch: pytest.MonkeyPatch,
        role: TenantAccountRole,
        status: int,
    ):
        """Admit editors before model publication and refuse other workspace roles."""
        from services.account.adapters import AccountIdentityGateway

        account = Account(name="Test User", email="test@example.com")
        account.id = str(uuid.uuid4())
        account._current_tenant = Tenant(name="Workspace")
        account._current_tenant.id = str(uuid.uuid4())
        account.role = role
        app_id = str(uuid.uuid4())
        scope = AppRequestContext(tenant_id=account._current_tenant.id, app_id=app_id)
        monkeypatch.setattr(AccountIdentityGateway, "load_user", mock.Mock(return_value=account))
        monkeypatch.setattr(ConsoleAppAdmission, "require_app", mock.Mock(return_value=scope))
        update = mock.Mock()
        monkeypatch.setattr(AppModelConfigService, "update", update)

        response = test_client.post(
            f"/console/api/apps/{app_id}/model-config",
            headers=auth_header,
            json={
                "model": {
                    "provider": "openai",
                    "name": "gpt-4",
                    "mode": "chat",
                    "completion_params": {"temperature": 0.7, "max_tokens": 1000},
                },
                "user_input_form": [],
                "dataset_query_variable": "",
                "pre_prompt": "You are a helpful assistant.",
                "agent_mode": {"enabled": False, "tools": []},
            },
        )

        assert response.status_code == status
        assert update.call_count == int(status == 200)
