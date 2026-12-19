"""Resolve the user's per-session model choice to a live ModelInstance.

The choice is Dify's model-selector shape (a ``model_config`` dict:
{provider, name, mode, completion_params}). Empty/None means "use the
tenant's configured default LLM". Workspace policy admission is handled by
the Builder cognition policy service.
"""

from typing import Any

from core.model_manager import ModelInstance, ModelManager
from graphon.model_runtime.entities.model_entities import ModelType
from runtime_contracts.instructions import ModelConfig


def normalize_completion_params(completion_params: dict[str, Any]) -> tuple[dict[str, Any], list[str] | None]:
    """Split ``stop`` out of completion_params (invoke_llm takes it separately)."""
    params = dict(completion_params or {})
    stop = params.pop("stop", None)
    if isinstance(stop, str):
        stop = [stop]
    elif stop is not None and not isinstance(stop, list):
        stop = list(stop)
    return params, stop


def resolve_model_instance(
    tenant_id: str, model_config: dict[str, Any] | None, *, account_id: str | None = None
) -> ModelInstance:
    """A chosen model_config -> that model; empty/None -> the tenant default LLM."""
    manager = ModelManager.for_tenant(tenant_id, user_id=account_id)
    if model_config:
        mc = ModelConfig.model_validate(model_config)
        return manager.get_model_instance(
            tenant_id=tenant_id, provider=mc.provider, model_type=ModelType.LLM, model=mc.name
        )
    return manager.get_default_model_instance(tenant_id=tenant_id, model_type=ModelType.LLM)


def resolved_model_names(tenant_id: str, model_config: dict[str, Any] | None) -> dict[str, str]:
    """Provider+name for display: the explicit pick, or the tenant default names."""
    if model_config:
        return {"provider": model_config.get("provider", ""), "name": model_config.get("name", "")}
    provider, name = ModelManager.for_tenant(tenant_id).get_default_provider_model_name(
        tenant_id=tenant_id, model_type=ModelType.LLM
    )
    return {"provider": provider or "", "name": name or ""}
