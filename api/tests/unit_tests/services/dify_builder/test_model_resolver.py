from dataclasses import dataclass

import pytest

from core.model_manager import ModelInstance, ModelManager
from graphon.model_runtime.entities.model_entities import ModelType
from services.dify_builder.agent import model_resolver
from tests.helpers.unit.core.model_fixtures import make_model_instance

MC = {
    "provider": "openai",
    "name": "gpt-4o",
    "mode": "chat",
    "completion_params": {"temperature": 0.5, "stop": ["\n\n"]},
}


@dataclass
class ModelSelection:
    manager: ModelManager
    instance: ModelInstance
    default_used: bool = False
    explicit_args: tuple[str, str, str, str] | None = None


def _manager(monkeypatch: pytest.MonkeyPatch) -> ModelSelection:
    manager = ModelManager.for_tenant(tenant_id="t1")
    instance = make_model_instance(provider="openai", model="gpt-4o")
    selection = ModelSelection(manager, instance)

    def explicit(*, tenant_id: str, provider: str, model_type: ModelType, model: str) -> ModelInstance:
        selection.explicit_args = (tenant_id, provider, str(model_type), model)
        return instance

    def default(**_kwargs: object) -> ModelInstance:
        selection.default_used = True
        return instance

    monkeypatch.setattr(manager, "get_model_instance", explicit)
    monkeypatch.setattr(manager, "get_default_model_instance", default)
    monkeypatch.setattr(manager, "get_default_provider_model_name", lambda **_kwargs: ("anthropic", "claude-sonnet-5"))
    monkeypatch.setattr(model_resolver.ModelManager, "for_tenant", lambda *_args, **_kwargs: manager)
    return selection


def test_resolve_explicit_model(monkeypatch: pytest.MonkeyPatch) -> None:
    mgr = _manager(monkeypatch)
    inst = model_resolver.resolve_model_instance("t1", MC)
    assert inst is mgr.instance
    assert mgr.explicit_args is not None
    assert mgr.explicit_args[1] == "openai"
    assert mgr.explicit_args[3] == "gpt-4o"
    assert mgr.explicit_args[2] == "llm"


def test_resolve_falls_back_to_default(monkeypatch: pytest.MonkeyPatch) -> None:
    mgr = _manager(monkeypatch)
    assert model_resolver.resolve_model_instance("t1", None) is mgr.instance
    assert mgr.default_used


def test_normalize_splits_stop() -> None:
    params, stop = model_resolver.normalize_completion_params({"temperature": 0.5, "stop": ["\n\n"]})
    assert params == {"temperature": 0.5}
    assert stop == ["\n\n"]


def test_normalize_string_stop_is_single_element_list() -> None:
    params, stop = model_resolver.normalize_completion_params({"temperature": 0.1, "stop": "END"})
    assert params == {"temperature": 0.1}
    assert stop == ["END"]
