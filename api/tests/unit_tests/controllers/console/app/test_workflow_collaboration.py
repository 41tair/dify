"""Online editor visibility through the composed Console graph and a real tenant-scoped app query."""

import inspect
from collections.abc import Callable
from unittest.mock import MagicMock, Mock, call

import pytest
from flask import Flask
from sqlalchemy.orm import Session
from werkzeug.exceptions import BadRequest

from controllers.console.app.workflow_collaboration import (
    MAX_WORKFLOW_ONLINE_USERS_REQUEST_IDS,
    WorkflowOnlineUsersApi,
    WorkflowOnlineUsersPayload,
)
from extensions.ext_application_services import ApplicationServices
from extensions.ext_redis import RedisClientWrapper
from machinery.context import RequestContext
from services.enterprise.rbac_service import RBACService
from services.rbac.contracts import MyPermissionsResponse, ResourceWhitelistResources
from tests.helpers.unit.model_factories import make_app

_CONTEXT = RequestContext("request", None, "editor", "tenant-1")


def _post(app: Flask, ids: list[str]) -> dict[str, object]:
    with app.test_request_context("/apps/workflows/online-users", method="POST", json={"app_ids": ids}):
        args = WorkflowOnlineUsersPayload(app_ids=ids)
        return inspect.unwrap(WorkflowOnlineUsersApi.post)(WorkflowOnlineUsersApi(), args, _CONTEXT)


@pytest.mark.parametrize("avatar_failure", [False, True])
def test_only_visible_tenant_apps_reach_redis_in_request_order(
    app: Flask,
    monkeypatch: pytest.MonkeyPatch,
    config_overrides: Callable[..., None],
    application_service_graph: ApplicationServices,
    sqlite_session: Session,
    redis_transport: tuple[RedisClientWrapper, MagicMock],
    avatar_failure: bool,
) -> None:
    monkeypatch.setitem(app.extensions, "application_services", application_service_graph)
    config_overrides(RBAC_ENABLED=True)
    sqlite_session.add_all(
        [
            make_app(app_id="maintained", maintainer="editor"),
            make_app(app_id="foreign", tenant_id="tenant-2", maintainer="editor"),
            make_app(app_id="hidden"),
            make_app(app_id="allowed"),
        ]
    )
    sqlite_session.commit()
    permissions = Mock(return_value=MyPermissionsResponse())
    whitelist = Mock(return_value=ResourceWhitelistResources(resource_ids=["allowed", "foreign", "missing"]))
    monkeypatch.setattr(RBACService.MyPermissions, "get", permissions)
    monkeypatch.setattr(RBACService.AppAccess, "whitelist_resources", whitelist)
    pipeline = Mock()
    pipeline.execute.return_value = [
        {
            b"sid-1": b'{"user_id":"u-1","username":"Alice","avatar":"old"}',
            b"sid-2": b'{"user_id":"u-2","username":"Bob"}',
        },
        {b"sid-3": b'{"user_id":"u-1","username":"Alice"}'},
    ]
    monkeypatch.setattr(redis_transport[0], "pipeline", Mock(return_value=pipeline))
    avatars = Mock(return_value={"u-1": "https://example.com/current"})
    if avatar_failure:
        avatars.side_effect = RuntimeError("profiles unavailable")
    monkeypatch.setattr(application_service_graph.accounts.avatar, "resolve_current_for_accounts", avatars)

    result = _post(app, [" allowed ", "foreign", "hidden", "missing", "maintained", "allowed", " "])

    alice = {"user_id": "u-1", "username": "Alice", "avatar": None if avatar_failure else "https://example.com/current"}
    assert result == {
        "data": [
            {"app_id": "allowed", "users": [alice, {"user_id": "u-2", "username": "Bob", "avatar": None}]},
            {"app_id": "maintained", "users": [alice]},
        ]
    }
    permissions.assert_called_once_with("tenant-1", "editor")
    whitelist.assert_called_once_with("tenant-1", "editor")
    assert pipeline.hgetall.call_args_list == [
        call("workflow_online_users:allowed"),
        call("workflow_online_users:maintained"),
    ]
    avatars.assert_called_once_with(account_ids=("u-1", "u-2"))


def test_empty_and_oversized_lists_skip_access_and_presence(
    app: Flask,
    monkeypatch: pytest.MonkeyPatch,
    application_service_graph: ApplicationServices,
    redis_transport: tuple[RedisClientWrapper, MagicMock],
    config_overrides: Callable[..., None],
) -> None:
    monkeypatch.setitem(app.extensions, "application_services", application_service_graph)
    config_overrides(RBAC_ENABLED=True)
    permissions, pipeline = Mock(), Mock()
    monkeypatch.setattr(RBACService.MyPermissions, "get", permissions)
    monkeypatch.setattr(redis_transport[0], "pipeline", pipeline)

    assert _post(app, [" ", ""]) == {"data": []}
    with pytest.raises(BadRequest, match="Maximum 1000 app_ids are allowed per request"):
        _post(app, [str(index) for index in range(MAX_WORKFLOW_ONLINE_USERS_REQUEST_IDS + 1)])
    permissions.assert_not_called()
    pipeline.assert_not_called()
