"""Testcontainers integration tests for controllers.web.site endpoints."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from flask import Flask
from sqlalchemy.orm import Session

from controllers.web.error import WebAppNotFoundError
from controllers.web.site import AppSiteApi, WebModelConfigResponse
from models import Tenant, TenantStatus
from models.enums import EndUserType
from models.model import App, AppMode, AppModelConfig, CustomizeTokenStrategy, EndUser, IconType, Site
from repositories.web_passport_repository import web_passport_identity
from services.entities.feature_entities import FeatureModel


@pytest.fixture
def app(flask_app_with_containers: Flask) -> Flask:
    return flask_app_with_containers


def _create_tenant(db_session: Session, *, status: TenantStatus = TenantStatus.NORMAL) -> Tenant:
    tenant = Tenant(name="test-tenant", status=status)
    db_session.add(tenant)
    db_session.commit()
    return tenant


def _create_app(db_session: Session, tenant_id: str, *, enable_site: bool = True) -> App:
    app_model = App(
        tenant_id=tenant_id,
        mode=AppMode.CHAT,
        name="test-app",
        enable_site=enable_site,
        enable_api=True,
    )
    db_session.add(app_model)
    db_session.commit()
    return app_model


def _create_site(db_session: Session, app_id: str) -> Site:
    site = _site_model(app_id=app_id)
    db_session.add(site)
    db_session.commit()
    return site


def _end_user(tenant_id: str, app_id: str) -> EndUser:
    return EndUser(
        tenant_id=tenant_id,
        app_id=app_id,
        type=EndUserType.BROWSER,
        session_id=f"session-{app_id}",
    )


def _site_model(*, app_id: str) -> Site:
    return Site(
        app_id=app_id,
        title="Site",
        icon_type=IconType.EMOJI,
        icon="robot",
        icon_background="#fff",
        description="desc",
        input_placeholder="Ask the app",
        default_language="en",
        chat_color_theme="light",
        chat_color_theme_inverted=False,
        custom_disclaimer="",
        customize_token_strategy=CustomizeTokenStrategy.NOT_ALLOW,
        code=f"code-{app_id[-6:]}",
        prompt_public=False,
        show_workflow_steps=True,
        use_icon_as_answer_icon=False,
    )


class TestAppSiteApi:
    @patch("services.feature_service.FeatureService.get_features")
    def test_happy_path(self, mock_features: MagicMock, app: Flask, db_session_with_containers: Session) -> None:
        app.config["RESTX_MASK_HEADER"] = "X-Fields"
        tenant = _create_tenant(db_session_with_containers)
        app_model = _create_app(db_session_with_containers, tenant.id)
        _create_site(db_session_with_containers, app_model.id)
        identity = web_passport_identity(
            app_model, _end_user(tenant.id, app_model.id), app_code=f"code-{app_model.id[-6:]}"
        )
        mock_features.return_value = FeatureModel(can_replace_logo=False)

        with app.test_request_context("/site"):
            result = AppSiteApi().get(identity.app, identity.end_user)

        assert result["app_id"] == app_model.id
        assert result["end_user_id"] == identity.end_user.id
        assert result["plan"] == "basic"
        assert result["enable_site"] is True
        assert result["mode"] == AppMode.CHAT

    def test_missing_site_raises_not_found(self, app: Flask, db_session_with_containers: Session) -> None:
        app.config["RESTX_MASK_HEADER"] = "X-Fields"
        tenant = _create_tenant(db_session_with_containers)
        app_model = _create_app(db_session_with_containers, tenant.id)
        identity = web_passport_identity(
            app_model, _end_user(tenant.id, app_model.id), app_code=f"code-{app_model.id[-6:]}"
        )

        with app.test_request_context("/site"):
            with pytest.raises(WebAppNotFoundError):
                AppSiteApi().get(identity.app, identity.end_user)

    def test_archived_tenant_raises_not_found(self, app: Flask, db_session_with_containers: Session) -> None:
        app.config["RESTX_MASK_HEADER"] = "X-Fields"
        tenant = _create_tenant(db_session_with_containers, status=TenantStatus.ARCHIVE)
        app_model = _create_app(db_session_with_containers, tenant.id)
        _create_site(db_session_with_containers, app_model.id)
        identity = web_passport_identity(
            app_model, _end_user(tenant.id, app_model.id), app_code=f"code-{app_model.id[-6:]}"
        )

        with app.test_request_context("/site"):
            with pytest.raises(WebAppNotFoundError):
                AppSiteApi().get(identity.app, identity.end_user)


class TestWebModelConfigResponse:
    def test_serializes_internal_model_config_properties_to_public_keys(self) -> None:
        model_config = AppModelConfig(
            app_id="app-test",
            opening_statement="Hello",
            suggested_questions='["Question?"]',
            suggested_questions_after_answer='{"enabled": true}',
            more_like_this='{"enabled": false}',
            model='{"provider": "openai", "name": "gpt-4o", "mode": "chat"}',
            user_input_form='[{"text-input": {"label": "Name", "variable": "name", "required": true}}]',
            pre_prompt="System prompt",
            created_by="account-1",
            updated_by="account-1",
        )

        dumped = WebModelConfigResponse.model_validate(model_config, from_attributes=True).model_dump(mode="json")

        assert dumped == {
            "opening_statement": "Hello",
            "suggested_questions": ["Question?"],
            "suggested_questions_after_answer": {"enabled": True},
            "more_like_this": {"enabled": False},
            "model": {"provider": "openai", "name": "gpt-4o", "mode": "chat"},
            "user_input_form": [{"text-input": {"label": "Name", "variable": "name", "required": True}}],
            "pre_prompt": "System prompt",
        }
