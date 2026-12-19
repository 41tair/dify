"""End-user resource reads use the tenant and app admitted by the bearer key."""

from datetime import datetime
from uuid import uuid4

import pytest
from flask import Flask
from flask_login import user_logged_in
from sqlalchemy import delete
from sqlalchemy.orm import Session

from controllers.service_api.end_user.end_user import EndUserApi
from controllers.service_api.end_user.error import EndUserNotFoundError
from machinery.context import AppRequestContext
from models.enums import EndUserType
from models.model import App, EndUser


@pytest.mark.parametrize("scope", ["same", "other_app", "other_tenant", "missing", "removed_after_login"])
def test_get_end_user(app: Flask, admitted_resource: AppRequestContext, sqlite_session: Session, scope: str) -> None:
    end_user_id = uuid4()
    user = EndUser(
        id=str(end_user_id),
        tenant_id=str(uuid4()) if scope == "other_tenant" else admitted_resource.tenant_id,
        app_id=str(uuid4()) if scope == "other_app" else admitted_resource.app_id,
        type=EndUserType.SERVICE_API,
        external_user_id="external-123",
        name="Alice",
        _is_anonymous=True,
        session_id="session-xyz",
    )
    user.created_at = datetime(2024, 1, 1)
    user.updated_at = datetime(2024, 1, 2)
    if scope != "missing":
        sqlite_session.add(user)
        sqlite_session.commit()

    def remove_app(_sender: object, **_kwargs: object) -> None:
        if scope == "removed_after_login":
            sqlite_session.execute(delete(App).where(App.id == admitted_resource.app_id))
            sqlite_session.commit()

    with (
        user_logged_in.connected_to(remove_app, app),
        app.test_request_context(f"/end-users/{end_user_id}", headers={"Authorization": "Bearer token"}),
    ):
        if scope != "same":
            with pytest.raises(EndUserNotFoundError):
                EndUserApi().get(end_user_id=end_user_id)
            return
        result = EndUserApi().get(end_user_id=end_user_id)

    assert result == {
        "id": str(end_user_id),
        "tenant_id": admitted_resource.tenant_id,
        "app_id": admitted_resource.app_id,
        "type": EndUserType.SERVICE_API.value,
        "external_user_id": "external-123",
        "name": "Alice",
        "is_anonymous": True,
        "session_id": "session-xyz",
        "created_at": "2024-01-01T00:00:00",
        "updated_at": "2024-01-02T00:00:00",
    }
