"""Authenticated members for Console App admission tests."""

from collections.abc import Callable

import pytest
from werkzeug.local import LocalProxy

from enums import DeploymentEdition
from enums.account import TenantAccountRole
from libs import login
from models.account import Account
from tests.helpers.unit.model_factories import make_account, make_tenant


@pytest.fixture
def console_editor(config_overrides: Callable[..., None], monkeypatch: pytest.MonkeyPatch) -> Account:
    """Provide an initialized editor and exercise the actual route gates without a browser token."""
    account = make_account(tenant=make_tenant(), role=TenantAccountRole.EDITOR, timezone="UTC")
    config_overrides(
        DEPLOYMENT_EDITION=DeploymentEdition.CLOUD, LOGIN_DISABLED=True, INIT_PASSWORD="", RBAC_ENABLED=False
    )
    monkeypatch.setattr(login, "current_user", LocalProxy(lambda: account))
    monkeypatch.setattr(login, "check_csrf_token", lambda *_: None)
    return account
