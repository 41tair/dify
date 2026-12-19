"""Integration tests for ChatMessageApi permission verification."""

import uuid
from unittest import mock

import pytest
from flask.testing import FlaskClient

from machinery.context import AppRequestContext
from models.account import Account, Tenant, TenantAccountRole
from services.account.adapters import AccountIdentityGateway
from services.app.console_admission import ConsoleAppAdmission
from services.app.console_generation import ConsoleGeneration, DebugResponse


class TestChatMessageApiPermissions:
    """Verify workspace role admission ahead of debugger dispatch."""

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
        """Only editors can dispatch a chat generation request."""
        account = Account(name="Test User", email="test@example.com")
        account.id = str(uuid.uuid4())
        account._current_tenant = Tenant(name="Workspace")
        account._current_tenant.id = str(uuid.uuid4())
        account.role = role
        app_id = str(uuid.uuid4())
        scope = AppRequestContext(tenant_id=account._current_tenant.id, app_id=app_id)
        monkeypatch.setattr(AccountIdentityGateway, "load_user", mock.Mock(return_value=account))
        monkeypatch.setattr(ConsoleAppAdmission, "require_app", mock.Mock(return_value=scope))
        generate = mock.Mock(return_value=DebugResponse({"message": "Test response"}, False))
        monkeypatch.setattr(ConsoleGeneration, "generate", generate)

        response = test_client.post(
            f"/console/api/apps/{app_id}/chat-messages",
            headers=auth_header,
            json={
                "inputs": {},
                "query": "Hello, world!",
                "model_config": {
                    "model": {"provider": "openai", "name": "gpt-4", "mode": "chat", "completion_params": {}}
                },
                "response_mode": "blocking",
            },
        )

        assert response.status_code == status
        assert generate.call_count == int(status == 200)
