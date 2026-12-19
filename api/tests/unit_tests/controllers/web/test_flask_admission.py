"""Web login availability precedes setup. Public status retains anonymous metadata."""

import pytest
from flask import Flask
from werkzeug.exceptions import NotFound

from controllers.web.flask_admission import web_anonymous_admission
from enums import DeploymentEdition
from machinery.context import RequestContext
from tests.helpers.unit.config_override import apply_config_overrides


@pytest.mark.parametrize("password", [True, False])
@pytest.mark.parametrize("edition", [DeploymentEdition.CLOUD, DeploymentEdition.COMMUNITY])
def test_login_is_hidden_before_setup(
    app: Flask, monkeypatch: pytest.MonkeyPatch, edition: DeploymentEdition, password: bool
) -> None:
    """An unavailable login method must return 404 without a setup query or view call."""
    apply_config_overrides(monkeypatch, DEPLOYMENT_EDITION=edition)

    @web_anonymous_admission(require_email_password_login=password, require_email_code_login=not password)
    def view(_self: object, _context: RequestContext) -> None:
        pytest.fail("unavailable login reached the handler")

    with app.test_request_context("/"), pytest.raises(NotFound):
        view(object())


def test_anonymous_context_has_no_account_or_workspace(app: Flask, monkeypatch: pytest.MonkeyPatch) -> None:
    """A public status request admits anonymous metadata even on a deployment without Web login."""
    apply_config_overrides(monkeypatch, DEPLOYMENT_EDITION=DeploymentEdition.CLOUD)

    @web_anonymous_admission()
    def view(_self: object, context: RequestContext) -> RequestContext:
        return context

    with app.test_request_context("/", headers={"X-Trace-Id": "trace"}):
        context = view(object())
    assert isinstance(context, RequestContext)
    assert (context.account_id, context.active_workspace_id) == ("", "")
    assert context.trace_id == "trace"
