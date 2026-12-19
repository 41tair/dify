from collections.abc import Callable

import pytest
from flask import Flask, g

from controllers.console.knowledge_fs.features import KnowledgeFSFeaturesApi
from controllers.console.workspace.error import AccountNotInitializedError
from controllers.console.wraps import _is_setup_completed
from enums.account import AccountStatus, TenantAccountRole
from tests.helpers.unit.model_factories import make_account, make_tenant


def test_get_knowledge_fs_features_serializes_deployment_availability(
    app: Flask, config_overrides: Callable[..., None]
) -> None:
    config_overrides(KNOWLEDGE_FS_ENABLED=False, LOGIN_DISABLED=True)
    _is_setup_completed.mark_success()
    with app.test_request_context():
        g._login_user = make_account(role=TenantAccountRole.NORMAL, tenant=make_tenant())
        result = KnowledgeFSFeaturesApi().get()
    assert result == {"upload_enabled": False, "agent_enabled": False}


def test_uninitialized_account_cannot_read_availability(app: Flask, config_overrides: Callable[..., None]) -> None:
    config_overrides(LOGIN_DISABLED=True)
    _is_setup_completed.mark_success()
    with app.test_request_context():
        g._login_user = make_account(status=AccountStatus.UNINITIALIZED, tenant=make_tenant())
        with pytest.raises(AccountNotInitializedError):
            KnowledgeFSFeaturesApi().get()
