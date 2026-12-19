"""Plugin admission with real SQLite identities and Flask-Login signals."""

from collections.abc import Callable

import pytest
from flask import Flask
from flask_login import user_logged_in
from pydantic import BaseModel, ValidationError
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import QueuePool
from werkzeug.exceptions import NotFound

from controllers.console.error import NotSetupError
from controllers.console.wraps import _is_setup_completed
from controllers.inner_api import api
from controllers.inner_api.plugin.plugin import PluginDownloadFileRequestApi, PluginFetchAppInfoApi
from controllers.inner_api.plugin.wraps import TenantUserPayload, get_user_tenant, plugin_data
from enums import DeploymentEdition
from extensions.ext_application_services import ApplicationServices
from libs.login import current_user
from models.enums import DEFAULT_END_USER_SESSION_ID
from models.model import EndUser
from tests.helpers.unit.model_factories import make_end_user, make_tenant


class TestTenantUserPayload:
    """Test TenantUserPayload Pydantic model"""

    def test_valid_payload(self) -> None:
        """Test valid payload passes validation"""
        data = {"tenant_id": "tenant123", "user_id": "user456"}
        payload = TenantUserPayload.model_validate(data)
        assert payload.tenant_id == "tenant123"
        assert payload.user_id == "user456"

    def test_missing_tenant_id(self) -> None:
        """Test missing tenant_id raises ValidationError"""
        with pytest.raises(ValidationError):
            TenantUserPayload.model_validate({"user_id": "user456"})

    def test_missing_user_id(self) -> None:
        """Test missing user_id raises ValidationError"""
        with pytest.raises(ValidationError):
            TenantUserPayload.model_validate({"tenant_id": "tenant123"})


class TestGetUserTenant:
    @pytest.fixture(autouse=True)
    def _services(
        self, app: Flask, application_service_graph: ApplicationServices, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(app.extensions, "application_services", application_service_graph)

    @pytest.mark.parametrize("user_id", ["", "session-1", "dbdc81c6-4aa9-4a3a-a849-4c12780340ba"])
    def test_login_and_view_receive_committed_identity(
        self, app: Flask, sqlite_session_factory: sessionmaker[Session], sqlite_engine: Engine, user_id: str
    ) -> None:
        with sqlite_session_factory.begin() as session:
            session.add(make_tenant())
            if user_id:
                session.add(make_end_user(end_user_id="dbdc81c6-4aa9-4a3a-a849-4c12780340ba", name="Existing"))

        pool = sqlite_engine.pool
        assert isinstance(pool, QueuePool)
        calls: list[str] = []

        def on_login(_sender: object, user: EndUser) -> None:
            assert pool.checkedout() == 0
            assert isinstance(user, EndUser)
            assert user.id == current_user.id
            with sqlite_session_factory() as check:
                persisted = check.get(EndUser, user.id)
                assert persisted is not None
                assert (
                    user.session_id == persisted.session_id == ("session-1" if user_id else DEFAULT_END_USER_SESSION_ID)
                )
                assert user.name == persisted.name
                assert user.type == persisted.type
            calls.append(user.id)

        @get_user_tenant
        def protected_view(**kwargs: object) -> dict[str, object]:
            assert pool.checkedout() == 0
            assert calls == [current_user.id]
            return kwargs

        with (
            app.test_request_context(json={"tenant_id": "tenant-1", "user_id": user_id}),
            user_logged_in.connected_to(on_login, sender=app),
        ):
            assert protected_view() == {"tenant_id": "tenant-1", "user_id": current_user.id}
            if user_id:
                assert current_user.id == "dbdc81c6-4aa9-4a3a-a849-4c12780340ba"

    @pytest.mark.parametrize(
        ("payload", "message"),
        [
            ({"user_id": "u"}, "tenant_id"),
            ({"tenant_id": "t"}, "user_id"),
            ({"tenant_id": "", "user_id": "u"}, "tenant_id is required"),
            ({"tenant_id": "missing", "user_id": "u"}, "tenant not found"),
        ],
    )
    def test_invalid_identity_prevents_login(
        self, app: Flask, sqlite_session: Session, payload: dict[str, str], message: str
    ) -> None:
        @get_user_tenant
        def view(**kwargs: object) -> None:
            pytest.fail("invalid identity must not reach the view")

        def fail_login(_sender: object, user: object) -> None:
            pytest.fail("invalid identity must not publish login")

        with app.test_request_context(method="POST", json=payload), user_logged_in.connected_to(fail_login, sender=app):
            with pytest.raises(ValueError, match=message):
                view()
        assert sqlite_session.scalar(select(EndUser)) is None

    def test_real_callback_rejects_before_provisioning(
        self, app: Flask, sqlite_session: Session, config_overrides: Callable[..., None]
    ) -> None:
        """A missing key, malformed body or invalid command cannot write an identity or emit login."""
        config_overrides(
            DEPLOYMENT_EDITION=DeploymentEdition.CLOUD, PLUGIN_DAEMON_KEY="enabled", INNER_API_KEY_FOR_PLUGIN="secret"
        )
        sqlite_session.add(make_tenant())
        sqlite_session.commit()
        payload = {"tenant_id": "tenant-1", "user_id": "external"}

        def fail_login(_sender: object, user: object) -> None:
            pytest.fail("rejected command logged in a user")

        with user_logged_in.connected_to(fail_login, sender=app):
            with app.test_request_context(method="POST", json={**payload, "app_id": "app"}), pytest.raises(NotFound):
                PluginFetchAppInfoApi(api).dispatch_request()
            with (
                app.test_request_context(method="POST", data="invalid", content_type="application/json"),
                pytest.raises(NotFound),
            ):
                PluginFetchAppInfoApi(api).dispatch_request()
            with (
                app.test_request_context(method="POST", json=payload, headers={"X-Inner-Api-Key": "secret"}),
                pytest.raises(ValueError, match="invalid payload"),
            ):
                PluginFetchAppInfoApi(api).dispatch_request()
        assert sqlite_session.scalar(select(EndUser)) is None

    def test_setup_order_for_callback_and_download(
        self, app: Flask, sqlite_session: Session, config_overrides: Callable[..., None]
    ) -> None:
        """Neither endpoint reveals setup to unauthenticated callers or provisions before setup."""
        config_overrides(
            DEPLOYMENT_EDITION=DeploymentEdition.COMMUNITY,
            INIT_PASSWORD="",
            PLUGIN_DAEMON_KEY="enabled",
            INNER_API_KEY_FOR_PLUGIN="secret",
        )
        sqlite_session.add(make_tenant())
        sqlite_session.commit()
        _is_setup_completed.reset_success()
        payload = {"tenant_id": "tenant-1", "user_id": "external", "app_id": "app"}
        for resource in (PluginFetchAppInfoApi, PluginDownloadFileRequestApi):
            with app.test_request_context(method="POST", json=payload), pytest.raises(NotFound):
                resource(api).dispatch_request()
            with (
                app.test_request_context(method="POST", json=payload, headers={"X-Inner-Api-Key": "secret"}),
                pytest.raises(NotSetupError),
            ):
                resource(api).dispatch_request()
        assert sqlite_session.scalar(select(EndUser)) is None

    def test_valid_command_logs_in_before_handler(
        self, app: Flask, sqlite_session: Session, config_overrides: Callable[..., None]
    ) -> None:
        """Authenticated commands still reach the handler with a committed identity."""
        config_overrides(
            DEPLOYMENT_EDITION=DeploymentEdition.CLOUD, PLUGIN_DAEMON_KEY="enabled", INNER_API_KEY_FOR_PLUGIN="secret"
        )
        sqlite_session.add(make_tenant())
        sqlite_session.commit()
        payload = {"tenant_id": "tenant-1", "user_id": "external", "app_id": "missing"}
        with app.test_request_context(method="POST", json=payload, headers={"X-Inner-Api-Key": "secret"}):
            with pytest.raises(ValueError, match="app not found"):
                PluginFetchAppInfoApi(api).dispatch_request()
            assert current_user.id == sqlite_session.scalar(select(EndUser.id).where(EndUser.session_id == "external"))


class PluginTestPayload(BaseModel):
    """Simple test payload class"""

    value: str | None = None


class TestPluginData:
    """Test plugin_data decorator"""

    def test_should_inject_valid_payload(self, app: Flask) -> None:
        """Test that valid payload is injected into kwargs"""

        # Arrange
        @plugin_data(payload_type=PluginTestPayload)
        def protected_view(
            payload: PluginTestPayload | None = None,
            **kwargs: object,
        ) -> PluginTestPayload:
            assert payload is not None
            return payload

        # Act
        with app.test_request_context(json={"value": "test_data"}):
            result = protected_view()

        # Assert
        assert result.value == "test_data"

    def test_should_raise_error_on_invalid_json(self, app: Flask) -> None:
        """Test that ValueError is raised when JSON parsing fails"""

        # Arrange
        @plugin_data(payload_type=PluginTestPayload)
        def protected_view(
            payload: PluginTestPayload | None = None,
            **kwargs: object,
        ) -> PluginTestPayload:
            assert payload is not None
            return payload

        # Act & Assert - Malformed JSON triggers ValueError
        with app.test_request_context(data="not valid json", content_type="application/json"):
            with pytest.raises(ValueError, match="invalid json") as exc_info:
                protected_view()
            # PEP 3134: the re-raised ValueError must chain the underlying JSON parse failure.
            assert exc_info.value.__cause__ is not None
            assert isinstance(exc_info.value.__cause__, Exception)

    def test_should_raise_error_on_invalid_payload(self, app: Flask) -> None:
        """Test that ValueError is raised when payload validation fails"""

        # Arrange
        class InvalidPayload(BaseModel):
            value: int

        @plugin_data(payload_type=InvalidPayload)
        def protected_view(
            payload: PluginTestPayload | None = None,
            **kwargs: object,
        ) -> PluginTestPayload:
            assert payload is not None
            return payload

        # Act & Assert
        with app.test_request_context(json={"data": "test"}):
            with pytest.raises(ValueError, match="invalid payload") as exc_info:
                protected_view()
            # PEP 3134: the re-raised ValueError must chain the underlying validation failure.
            assert exc_info.value.__cause__ is not None
            assert isinstance(exc_info.value.__cause__, ValidationError)

    def test_should_work_as_parameterized_decorator(self, app: Flask) -> None:
        """Test that decorator works when used with parentheses"""

        # Arrange
        @plugin_data(payload_type=PluginTestPayload)
        def protected_view(
            payload: PluginTestPayload | None = None,
            **kwargs: object,
        ) -> PluginTestPayload:
            assert payload is not None
            return payload

        # Act
        with app.test_request_context(json={"value": "parameterized"}):
            result = protected_view()

        # Assert
        assert result.value == "parameterized"
