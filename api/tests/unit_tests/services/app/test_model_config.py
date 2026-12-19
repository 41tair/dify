"""Publication uses real App versions and isolated provider and credential boundaries."""

import json
from dataclasses import replace

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, object_session

from enums.app import AppMode
from events.app_event import app_model_config_was_updated
from events.event_handlers.update_app_dataset_join_when_app_model_config_updated import handle
from extensions.application_services.app import AppServices
from machinery.context import AppRequestContext, RequestContext
from models.dataset import AppDatasetJoin
from models.model import App, AppModelConfig
from runtime_contracts.agent_tool import AgentToolEntity
from services.app.model_config import ToolParameters
from services.errors.app import ConsoleAppNotFoundError
from tests.helpers.unit.model_factories import make_app

CONTEXT = RequestContext("request", None, "user", "tenant-1")
APP = AppRequestContext(tenant_id="tenant-1", app_id="app-1")


def tool(name: str, secret: str) -> dict[str, object]:
    """Build a persisted or submitted tool in the historical wire shape."""
    return {
        "provider_id": "provider",
        "provider_type": "builtin",
        "tool_name": name,
        "tool_parameters": {"secret": secret},
        "credential_id": "credential",
    }


def persist(session: Session, *, mode: AppMode, tools: list[dict[str, object]]) -> None:
    """Commit a previous version and association for testing publication in a separate session."""
    version = AppModelConfig(app_id=APP.app_id, created_by="creator", updated_by="creator")
    version.agent_mode = json.dumps({"enabled": True, "strategy": "react", "tools": tools})
    session.add_all(
        [
            version,
            make_app(mode=mode, app_model_config_id=version.id),
            AppDatasetJoin(app_id=APP.app_id, dataset_id="old"),
        ]
    )
    session.commit()


@pytest.mark.parametrize("mode", [AppMode.CHAT, AppMode.COMPLETION, AppMode.AGENT_CHAT])
@pytest.mark.parametrize("fail", [False, True])
def test_publication_and_event_are_atomic(
    sqlite_session: Session, app_services: AppServices, monkeypatch: pytest.MonkeyPatch, mode: AppMode, fail: bool
) -> None:
    """A failed listener reverts version, pointer and joins together, after the independent compatibility upgrade."""
    persist(sqlite_session, mode=mode, tools=[])
    original_id = sqlite_session.scalar(select(App.app_model_config_id))
    sqlite_session.commit()
    observed: list[str] = []

    def listener(sender: App, *, app_model_config: AppModelConfig, session: Session) -> None:
        assert object_session(sender) is session
        assert object_session(app_model_config) is session
        assert sender.app_model_config_id == app_model_config.id
        assert app_model_config.created_by == app_model_config.updated_by == CONTEXT.account_id
        assert sender.updated_by == CONTEXT.account_id
        observed.append(app_model_config.id)
        handle(sender, app_model_config=app_model_config, session=session)
        assert session.scalar(select(func.count()).select_from(AppDatasetJoin)) == 0
        if fail:
            raise RuntimeError("listener failed")

    monkeypatch.setattr(app_model_config_was_updated, "send", listener)
    service = replace(app_services.model_config, validate=lambda **_kw: {"pre_prompt": "hello"})
    if fail:
        with pytest.raises(RuntimeError, match="listener failed"):
            service.update(CONTEXT, APP, {})
    else:
        service.update(CONTEXT, APP, {})

    sqlite_session.expire_all()
    app = sqlite_session.get(App, APP.app_id)
    assert app is not None
    assert app.mode == AppMode.AGENT_CHAT
    assert len(observed) == 1
    assert app.app_model_config_id == (original_id if fail else observed[0])
    assert sqlite_session.scalar(select(func.count()).select_from(AppModelConfig)) == (1 if fail else 2)
    assert sqlite_session.scalar(select(func.count()).select_from(AppDatasetJoin)) == int(fail)


@pytest.mark.parametrize("value", ["masked", "replacement"])
def test_tool_secrets_keep_masks_and_reuse_the_original_resolution(
    sqlite_session: Session, app_services: AppServices, value: str
) -> None:
    """Restore masks, encrypt new secrets, and retain unavailable tools with placeholders."""
    persist(sqlite_session, mode=AppMode.AGENT_CHAT, tools=[tool("existing", "ciphertext")])
    calls: list[str] = []

    class Parameters:
        def decrypt_tool_parameters(self, parameters: dict[str, object]) -> dict[str, object]:
            assert parameters == {"secret": "ciphertext"}
            calls.append("decrypt")
            return {"secret": "cleartext"}

        def mask_tool_parameters(self, parameters: dict[str, object]) -> dict[str, object]:
            assert parameters == {"secret": "cleartext"}
            calls.append("mask")
            return {"secret": "masked"}

        def delete_tool_parameters_cache(self) -> None:
            calls.append("invalidate")

        def encrypt_tool_parameters(self, parameters: dict[str, object]) -> dict[str, object]:
            if parameters == {"secret": "first-secret"}:
                calls.append("encrypt-new")
                return {"secret": "first-ciphertext"}
            assert parameters == {"secret": "cleartext" if value == "masked" else "replacement"}
            calls.append("encrypt")
            return {"secret": "new-ciphertext"}

    def resolve(app: AppRequestContext, actor: str, entry: AgentToolEntity) -> Parameters:
        assert app == APP
        assert actor == CONTEXT.account_id
        assert entry.credential_id == "credential"
        calls.append(entry.tool_name)
        if entry.tool_name == "unavailable":
            raise ValueError("missing provider")
        return Parameters()

    unavailable = tool("unavailable", "")
    submitted = [tool("existing", value), unavailable, tool("new", "first-secret")]
    service = replace(
        app_services.model_config, validate=lambda **_kw: {"agent_mode": {"tools": submitted}}, parameters=resolve
    )
    service.update(CONTEXT, APP, {})
    assert submitted[0] == tool("existing", value)
    assert calls == [
        "existing",
        "decrypt",
        "mask",
        "invalidate",
        "encrypt",
        "unavailable",
        "new",
        "invalidate",
        "encrypt-new",
    ]
    version = sqlite_session.scalar(select(AppModelConfig).where(AppModelConfig.created_by == CONTEXT.account_id))
    assert version is not None
    assert version.agent_mode_dict["tools"] == [
        tool("existing", "new-ciphertext"),
        unavailable,
        tool("new", "first-ciphertext"),
    ]


def test_cross_workspace_or_missing_source_cannot_reach_validation(
    app_services: AppServices, sqlite_session: Session
) -> None:
    """Both the actor's workspace and the stored App owner must match the admitted scope."""
    persist(sqlite_session, mode=AppMode.AGENT_CHAT, tools=[])
    foreign = replace(APP, tenant_id="foreign")
    with pytest.raises(ConsoleAppNotFoundError):
        app_services.model_config.update(CONTEXT, foreign, {})
    with pytest.raises(ConsoleAppNotFoundError):
        app_services.model_config.update(CONTEXT._replace(active_workspace_id="foreign"), foreign, {})


def test_missing_agent_configuration_is_checked_after_validation(
    app_services: AppServices, sqlite_session: Session
) -> None:
    """An explicit Agent App cannot silently replace a missing or foreign configuration."""
    sqlite_session.add(make_app(mode=AppMode.AGENT_CHAT))
    sqlite_session.commit()
    service = replace(app_services.model_config, validate=lambda **_kw: {})
    with pytest.raises(ValueError, match="Original app model config not found"):
        service.update(CONTEXT, APP, {})
    assert sqlite_session.scalar(select(func.count()).select_from(AppModelConfig)) == 0


def test_unresolved_tool_cannot_publish_unclassified_secrets(
    sqlite_session: Session, app_services: AppServices
) -> None:
    """When provider metadata is unavailable, fail publication before writing any submitted values."""
    persist(sqlite_session, mode=AppMode.AGENT_CHAT, tools=[])

    def unavailable(_app: AppRequestContext, _actor: str, _entry: AgentToolEntity) -> ToolParameters:
        raise ValueError("missing provider")

    config = {"agent_mode": {"tools": [tool("missing", "unprotected")]}}
    service = replace(app_services.model_config, validate=lambda **_kw: config, parameters=unavailable)
    with pytest.raises(ValueError, match="without a resolved provider"):
        service.update(CONTEXT, APP, {})
    assert sqlite_session.scalar(select(func.count()).select_from(AppModelConfig)) == 1
