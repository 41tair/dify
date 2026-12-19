from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import UTC, datetime
from inspect import unwrap
from unittest.mock import MagicMock

import pytest
from flask import Flask
from werkzeug.exceptions import UnprocessableEntity

from constants import HIDDEN_VALUE
from controllers.console.extension import (
    APIBasedExtensionAPI,
    APIBasedExtensionDetailAPI,
    APIBasedExtensionPayload,
    CodeBasedExtensionAPI,
)
from controllers.console.workspace.error import AccountNotInitializedError
from enums import DeploymentEdition
from extensions.ext_application_services import ApplicationServices
from machinery.context import RequestContext
from models.account import Account, AccountStatus
from runtime_contracts.code_based_extension import ExtensionMetadata
from services.api_based_extension_application_service import (
    APIBasedExtensionInput,
    APIBasedExtensionNameConflictError,
    APIBasedExtensionNotFoundError,
    APIBasedExtensionRecord,
    APIBasedExtensionUpdate,
)
from services.code_based_extension_service import CodeBasedExtensionService
from tests.helpers.unit.config_override import apply_config_overrides
from tests.helpers.unit.model_factories import make_account, make_tenant


def _record(
    *,
    name: str = "Sample Extension",
    api_endpoint: str = "https://example.com/api",
    api_key: str = "super-secret-key",
) -> APIBasedExtensionRecord:
    return APIBasedExtensionRecord(
        id=str(uuid.uuid4()),
        name=name,
        api_endpoint=api_endpoint,
        api_key=api_key,
        created_at=datetime(2024, 1, 1, 12, 0, tzinfo=UTC),
    )


def _masked_api_key(api_key: str) -> str:
    if len(api_key) <= 8:
        return api_key[0] + "******" + api_key[-1]
    return api_key[:3] + "******" + api_key[-3:]


@pytest.fixture(autouse=True)
def workspace_member(monkeypatch: pytest.MonkeyPatch) -> Account:
    """Provide a signed-in member and keep workspace resolution and initialization checks active."""
    account = make_account(account_id="account-123", tenant=make_tenant(tenant_id="tenant-123"))
    apply_config_overrides(
        monkeypatch, DEPLOYMENT_EDITION=DeploymentEdition.CLOUD, INIT_PASSWORD="", LOGIN_DISABLED=True
    )
    monkeypatch.setattr("libs.login.current_user", account)
    return account


def test_extension_admission_precedes_query_validation(app: Flask, workspace_member: Account) -> None:
    """An invalid account is rejected before the missing module can produce a validation error."""
    workspace_member.status = AccountStatus.UNINITIALIZED
    with app.test_request_context("/console/api/code-based-extension"), pytest.raises(AccountNotInitializedError):
        CodeBasedExtensionAPI().get()


@pytest.fixture(autouse=True)
def _restx_mask_defaults(app: Flask) -> None:
    app.config.setdefault("RESTX_MASK_HEADER", "X-Fields")
    app.config.setdefault("RESTX_MASK_SWAGGER", False)


@pytest.fixture
def request_context() -> RequestContext:
    return RequestContext(
        request_id="request-1",
        trace_id=None,
        account_id="account-123",
        active_workspace_id="tenant-123",
    )


@pytest.fixture
def extensions_service(
    app: Flask, application_service_graph: ApplicationServices, monkeypatch: pytest.MonkeyPatch
) -> MagicMock:
    service = MagicMock(spec=application_service_graph.api_based_extensions)
    monkeypatch.setitem(
        app.extensions, "application_services", replace(application_service_graph, api_based_extensions=service)
    )
    return service


def test_code_based_extension_get_returns_service_data(
    app: Flask, application_service_graph: ApplicationServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After admission the response must exclude runtime metadata and builtins."""

    def lookup(module: str) -> tuple[ExtensionMetadata, ...]:
        assert module == "workflow.tools"
        return (ExtensionMetadata(name="custom_tool", label={"en-US": "Custom tool"}, form_schema=[], builtin=False),)

    services = replace(application_service_graph, code_based_extensions=CodeBasedExtensionService(lookup))
    monkeypatch.setitem(app.extensions, "application_services", services)
    with app.test_request_context("/console/api/code-based-extension?module=workflow.tools"):
        response = CodeBasedExtensionAPI().get()

    assert response == {
        "module": "workflow.tools",
        "data": [{"name": "custom_tool", "label": {"en-US": "Custom tool"}, "form_schema": []}],
    }


def test_code_based_extension_unknown_module(
    app: Flask, application_service_graph: ApplicationServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The composed query raises the original validation error for unknown modules."""
    monkeypatch.setitem(app.extensions, "application_services", application_service_graph)
    with app.test_request_context("/console/api/code-based-extension?module=unknown"):
        with pytest.raises(ValueError, match="^Extension Module unknown not found$"):
            CodeBasedExtensionAPI().get()


def test_code_based_extension_get_rejects_a_missing_module(app: Flask) -> None:
    """`module` is required, so this is what covers the decorator's rejection path."""
    with app.test_request_context("/console/api/code-based-extension", method="GET"):
        with pytest.raises(UnprocessableEntity):
            CodeBasedExtensionAPI().get()


class TestAPIBasedExtensionAPI:
    def test_get_lists_workspace_extensions_with_masked_keys(
        self, app: Flask, request_context: RequestContext, extensions_service: MagicMock
    ) -> None:
        extension = _record(name="Weather API", api_key="abcdefghi123")
        extensions_service.list_extensions.return_value = (extension,)

        with app.test_request_context("/console/api/api-based-extension", method="GET"):
            response = unwrap(APIBasedExtensionAPI().get)(APIBasedExtensionAPI(), request_context)

        extensions_service.list_extensions.assert_called_once_with(request_context)
        assert response == [
            {
                "id": extension.id,
                "name": "Weather API",
                "api_endpoint": extension.api_endpoint,
                "api_key": _masked_api_key("abcdefghi123"),
                "created_at": int(extension.created_at.timestamp()),
            }
        ]

    def test_post_creates_extension_and_masks_the_submitted_key(
        self, app: Flask, request_context: RequestContext, extensions_service: MagicMock
    ) -> None:
        created = _record(name="Docs API", api_endpoint="https://docs.example.com/hook", api_key="plain-secret")
        extensions_service.create_extension.return_value = created
        payload = APIBasedExtensionPayload(
            name="Docs API", api_endpoint="https://docs.example.com/hook", api_key="plain-secret"
        )

        with app.test_request_context("/console/api/api-based-extension", method="POST"):
            result = unwrap(APIBasedExtensionAPI().post)(APIBasedExtensionAPI(), payload, request_context)

        extensions_service.create_extension.assert_called_once_with(
            request_context,
            APIBasedExtensionInput(
                name="Docs API", api_endpoint="https://docs.example.com/hook", api_key="plain-secret"
            ),
        )
        assert isinstance(result, tuple)
        response, status = result
        assert status == 201
        assert isinstance(response, dict)
        assert response["id"] == created.id
        assert response["name"] == "Docs API"
        assert response["api_key"] == _masked_api_key("plain-secret")

    def test_post_maps_domain_errors_to_legacy_value_error(
        self, app: Flask, request_context: RequestContext, extensions_service: MagicMock
    ) -> None:
        extensions_service.create_extension.side_effect = APIBasedExtensionNameConflictError()
        payload = APIBasedExtensionPayload(name="Docs API", api_endpoint="https://docs.example.com", api_key="secret")

        with app.test_request_context("/console/api/api-based-extension", method="POST"):
            with pytest.raises(ValueError, match="name must be unique"):
                unwrap(APIBasedExtensionAPI().post)(APIBasedExtensionAPI(), payload, request_context)


class TestAPIBasedExtensionDetailAPI:
    def test_get_fetches_extension(
        self, app: Flask, request_context: RequestContext, extensions_service: MagicMock
    ) -> None:
        extension = _record(name="Docs API", api_key="abcdefg12345")
        extensions_service.get_extension.return_value = extension
        extension_id = uuid.uuid4()

        with app.test_request_context(f"/console/api/api-based-extension/{extension_id}", method="GET"):
            response = unwrap(APIBasedExtensionDetailAPI().get)(
                APIBasedExtensionDetailAPI(), request_context, extension_id
            )

        extensions_service.get_extension.assert_called_once_with(request_context, str(extension_id))
        assert isinstance(response, dict)
        assert response["id"] == extension.id
        assert response["name"] == "Docs API"
        assert response["api_key"] == _masked_api_key("abcdefg12345")

    def test_get_maps_missing_extension_to_legacy_value_error(
        self, app: Flask, request_context: RequestContext, extensions_service: MagicMock
    ) -> None:
        extensions_service.get_extension.side_effect = APIBasedExtensionNotFoundError()
        extension_id = uuid.uuid4()

        with app.test_request_context(f"/console/api/api-based-extension/{extension_id}", method="GET"):
            with pytest.raises(ValueError, match="not found"):
                unwrap(APIBasedExtensionDetailAPI().get)(APIBasedExtensionDetailAPI(), request_context, extension_id)

    def test_post_keeps_hidden_api_key(
        self, app: Flask, request_context: RequestContext, extensions_service: MagicMock
    ) -> None:
        updated = _record(name="Docs API Updated", api_endpoint="https://docs.example.com/v2", api_key="keep-me")
        extensions_service.update_extension.return_value = updated
        payload = APIBasedExtensionPayload(
            name="Docs API Updated", api_endpoint="https://docs.example.com/v2", api_key=HIDDEN_VALUE
        )
        extension_id = uuid.uuid4()

        with app.test_request_context(f"/console/api/api-based-extension/{extension_id}", method="POST"):
            response = unwrap(APIBasedExtensionDetailAPI().post)(
                APIBasedExtensionDetailAPI(), payload, request_context, extension_id
            )

        extensions_service.update_extension.assert_called_once_with(
            request_context,
            str(extension_id),
            APIBasedExtensionUpdate(name="Docs API Updated", api_endpoint="https://docs.example.com/v2", api_key=None),
        )
        assert isinstance(response, dict)
        assert response["name"] == "Docs API Updated"
        assert response["api_key"] == _masked_api_key("keep-me")

    def test_post_forwards_a_new_api_key(
        self, app: Flask, request_context: RequestContext, extensions_service: MagicMock
    ) -> None:
        updated = _record(name="Docs API Updated", api_endpoint="https://docs.example.com/v2", api_key="new-secret")
        extensions_service.update_extension.return_value = updated
        payload = APIBasedExtensionPayload(
            name="Docs API Updated", api_endpoint="https://docs.example.com/v2", api_key="new-secret"
        )
        extension_id = uuid.uuid4()

        with app.test_request_context(f"/console/api/api-based-extension/{extension_id}", method="POST"):
            response = unwrap(APIBasedExtensionDetailAPI().post)(
                APIBasedExtensionDetailAPI(), payload, request_context, extension_id
            )

        update = extensions_service.update_extension.call_args.args[2]
        assert update.api_key == "new-secret"
        assert isinstance(response, dict)
        assert response["api_key"] == _masked_api_key("new-secret")

    def test_delete_removes_extension(
        self, app: Flask, request_context: RequestContext, extensions_service: MagicMock
    ) -> None:
        extension_id = uuid.uuid4()

        with app.test_request_context(f"/console/api/api-based-extension/{extension_id}", method="DELETE"):
            result = unwrap(APIBasedExtensionDetailAPI().delete)(
                APIBasedExtensionDetailAPI(), request_context, extension_id
            )

        extensions_service.delete_extension.assert_called_once_with(request_context, str(extension_id))
        assert isinstance(result, tuple)
        response, status = result
        assert status == 204
        assert response == ""

    def test_delete_maps_missing_extension_to_legacy_value_error(
        self, app: Flask, request_context: RequestContext, extensions_service: MagicMock
    ) -> None:
        extensions_service.delete_extension.side_effect = APIBasedExtensionNotFoundError()
        extension_id = uuid.uuid4()

        with app.test_request_context(f"/console/api/api-based-extension/{extension_id}", method="DELETE"):
            with pytest.raises(ValueError, match="not found"):
                unwrap(APIBasedExtensionDetailAPI().delete)(APIBasedExtensionDetailAPI(), request_context, extension_id)
