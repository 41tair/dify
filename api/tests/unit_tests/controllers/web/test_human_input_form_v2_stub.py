from datetime import datetime

import pytest
from flask import Flask

from controllers.web import human_input_form_access_request as controller
from extensions.ext_application_services import ApplicationServices
from libs.external_api import ExternalApi
from services.human_input_v2.upload_contracts import HumanInputUploadToken


def test_public_v2_upload_token_uses_independent_route(
    app: Flask, application_service_graph: ApplicationServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = application_service_graph.human_input_v2_file_uploads
    grant = HumanInputUploadToken(upload_token="hitl_v2_upload_grant", expires_at=datetime(2030, 1, 1))
    monkeypatch.setattr(service, "issue_public_upload_token", lambda _form_token: grant)
    monkeypatch.setattr(controller, "application_services", lambda: application_service_graph)
    ExternalApi(app).add_namespace(controller.web_ns)
    client = app.test_client()
    response = client.post("/form/human-input/v2/public/token/upload-token")
    assert response.status_code == 200
    assert response.json == {"upload_token": "hitl_v2_upload_grant", "expires_at": 1893456000}
    assert client.post("/form/human-input/token/upload-token").status_code == 404
