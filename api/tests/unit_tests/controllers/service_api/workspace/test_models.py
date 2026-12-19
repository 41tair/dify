import pytest

from controllers.service_api.workspace import models
from extensions.ext_application_services import ApplicationServices
from machinery.context import RequestContext
from services.entities.model_provider_entities import ProviderWithModelsResponse


def test_available_models_uses_admitted_workspace_and_preserves_data_envelope(
    application_service_graph: ApplicationServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    def available(*, tenant_id: str, model_type: str) -> list[ProviderWithModelsResponse]:
        assert (tenant_id, model_type) == ("ws", "rerank")
        return []

    monkeypatch.setattr(models, "application_services", lambda: application_service_graph)
    monkeypatch.setattr(application_service_graph.model_catalog.models, "by_type", available)
    context = RequestContext(request_id="request", trace_id=None, account_id="", active_workspace_id="ws")
    assert models.ModelProviderAvailableModelApi().get(context, "rerank") == {"data": []}
