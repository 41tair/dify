"""The generation runtime consumes the same publication and browser identity verified at admission."""

from dataclasses import replace

import pytest
from sqlalchemy.orm import object_session

from adapters.app.public_generation import web_generation_models
from models.enums import EndUserType
from services.errors.conversation import GenerationScopeMismatchError
from tests.helpers.unit.web_passport import passport_app, passport_user


@pytest.mark.parametrize("mode", ["completion", "chat", "advanced-chat", "workflow", "agent"])
@pytest.mark.parametrize("account", [None, "account"])
def test_preserves_admitted_generation_snapshot(mode: str, account: str | None) -> None:
    """Adapting a guest or Account requires no session and must preserve runtime and attribution fields."""
    snapshot = replace(passport_app(mode), tracing="trace", max_active_requests=7)
    actor = replace(passport_user(), account_id=account, external_user_id="external", anonymous=account is None)

    app, user = web_generation_models(snapshot, actor)

    assert object_session(app) is None
    assert object_session(user) is None
    assert (app.id, app.tenant_id, app.mode) == (snapshot.id, snapshot.tenant_id, mode)
    assert (app.workflow_id, app.app_model_config_id) == (snapshot.workflow_id, snapshot.app_model_config_id)
    assert (app.tracing, app.max_active_requests) == ("trace", 7)
    assert (user.id, user.app_id, user.tenant_id) == (actor.id, app.id, app.tenant_id)
    assert (user.type, user.session_id, user.account_id) == (EndUserType.BROWSER, actor.session_id, account)
    assert (user.external_user_id, user._is_anonymous) == ("external", account is None)


@pytest.mark.parametrize("actor_field", ["app_id", "tenant_id"])
def test_rejects_foreign_actor(actor_field: str) -> None:
    """Fail before constructing a runtime actor if the admitted pair was accidentally mixed."""
    actor = (
        replace(passport_user(), app_id="foreign")
        if actor_field == "app_id"
        else replace(passport_user(), tenant_id="foreign")
    )
    with pytest.raises(GenerationScopeMismatchError, match="matching app"):
        web_generation_models(passport_app("chat"), actor)
