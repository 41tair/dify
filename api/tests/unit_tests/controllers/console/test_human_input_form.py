from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from inspect import unwrap

import pytest
from flask import Flask, Response
from sqlalchemy.orm import Session, sessionmaker

from controllers.common.errors import NotFoundError
from controllers.common.human_input import HumanInputFormSubmitPayload
from controllers.common.human_input_reads import FormSubmittedError
from controllers.console.human_input_form import (
    ConsoleHumanInputFormApi,
    ConsoleWorkflowEventsApi,
    _jsonify_form_definition,
)
from controllers.console.workspace.error import AccountNotInitializedError
from domain.human_input.delivery import DeliveryMethodType
from domain.human_input.enums import HumanInputFormKind, HumanInputFormStatus, ValueSourceType
from domain.human_input.node import FormDefinition, SelectInputConfig, StringListSource, UserActionConfig
from domain.human_input.recipients import RecipientType
from enums.account import AccountStatus
from extensions.ext_application_services import ApplicationServices
from machinery.context import RequestContext
from models.human_input import HumanInputDelivery, HumanInputForm, HumanInputFormRecipient
from repositories.workflow.human_input.form_repository import HumanInputFormRecord
from services.human_input_service import Form, HumanInputService
from services.human_input_v2.form_contracts import FormDefinitionV1
from tests.helpers.unit.config_override import apply_config_overrides
from tests.helpers.unit.model_factories import make_account


def _form(
    *,
    definition: FormDefinition,
    tenant_id: str = "tenant-1",
    recipient_type: RecipientType | None = None,
) -> Form:
    """Build a real ``Form`` around a record so no test double is needed."""
    expiration = definition.expiration_time
    record = HumanInputFormRecord(
        form_id="form-1",
        workflow_run_id=None,
        node_id="node-1",
        tenant_id=tenant_id,
        app_id="app-1",
        form_kind=HumanInputFormKind.RUNTIME,
        definition=definition,
        rendered_content=definition.rendered_content,
        created_at=expiration,
        expiration_time=expiration,
        status=HumanInputFormStatus.WAITING,
        selected_action_id=None,
        submitted_data=None,
        submitted_at=None,
        submission_user_id=None,
        submission_end_user_id=None,
        completed_by_recipient_id=None,
        recipient_id=None,
        recipient_type=recipient_type,
        access_token=None,
    )
    return Form(record)


@pytest.fixture(autouse=True)
def bind_form_queries(app: Flask, application_service_graph: ApplicationServices) -> None:
    app.extensions["application_services"] = application_service_graph


def test_jsonify_form_definition() -> None:
    expiration = datetime(2024, 1, 1, tzinfo=UTC)
    definition = FormDefinition(
        form_content="# Title",
        rendered_content="# Title",
        expiration_time=expiration,
    )
    form = _form(definition=definition)

    response = _jsonify_form_definition(FormDefinitionV1(form.get_definition().model_dump(), form.expiration_time))

    assert isinstance(response, Response)
    payload = json.loads(response.get_data(as_text=True))
    assert payload["expiration_time"] == int(expiration.timestamp())


def test_get_form_definition_success(app: Flask, monkeypatch: pytest.MonkeyPatch) -> None:
    expiration = datetime(2024, 1, 1, tzinfo=UTC)
    definition = FormDefinition(
        form_content="# Pick one",
        rendered_content="# Rendered prompt",
        expiration_time=expiration,
    )
    form = _form(definition=definition, tenant_id="tenant-1", recipient_type=RecipientType.CONSOLE)
    resolved_input = SelectInputConfig(
        output_variable_name="choice",
        option_source=StringListSource(type=ValueSourceType.CONSTANT, value=["a"]),
    )

    monkeypatch.setattr(HumanInputService, "get_form_by_token", lambda self, token: form)
    monkeypatch.setattr(HumanInputService, "resolve_form_inputs", lambda self, value: [resolved_input])

    api = ConsoleHumanInputFormApi()
    handler = unwrap(api.get)

    with app.test_request_context("/console/api/form/human_input/token", method="GET"):
        response = handler(api, RequestContext("id", None, "user", "tenant-1"), form_token="token")

    payload = json.loads(response.get_data(as_text=True))
    assert payload["form_content"] == definition.form_content
    assert payload["rendered_content"] == definition.rendered_content
    assert payload["inputs"] == [resolved_input.model_dump(mode="json")]


def test_get_form_definition_not_found(app: Flask, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(HumanInputService, "get_form_by_token", lambda self, token: None)

    api = ConsoleHumanInputFormApi()
    handler = unwrap(api.get)

    with app.test_request_context("/console/api/form/human_input/token", method="GET"):
        with pytest.raises(NotFoundError):
            handler(api, RequestContext("id", None, "user", "tenant-1"), form_token="token")


@pytest.mark.parametrize(
    ("tenant", "recipient", "message"),
    [
        ("tenant-1", RecipientType.EMAIL_MEMBER, "form not found"),
        ("tenant-1", RecipientType.STANDALONE_WEB_APP, "form not found"),
        ("foreign", RecipientType.EMAIL_MEMBER, "App not found"),
        ("foreign", RecipientType.CONSOLE, "App not found"),
    ],
)
def test_post_checks_tenant_before_recipient(app: Flask, tenant: str, recipient: RecipientType, message: str) -> None:
    definition = FormDefinition(
        form_content="review", rendered_content="review", expiration_time=datetime(2099, 1, 1, tzinfo=UTC)
    )
    form = _form(definition=definition, tenant_id=tenant, recipient_type=recipient)
    services = app.extensions["application_services"]
    commands = services.human_input_commands
    v1 = replace(commands.v1, get_form_by_token=lambda _token: form)
    app.extensions["application_services"] = replace(services, human_input_commands=replace(commands, v1=v1))
    with (
        app.test_request_context("/console/api/form/human_input/token", method="POST"),
        pytest.raises(NotFoundError) as error,
    ):
        unwrap(ConsoleHumanInputFormApi.post)(
            ConsoleHumanInputFormApi(),
            HumanInputFormSubmitPayload(inputs={}, action="approve"),
            RequestContext("id", None, "user-1", "tenant-1"),
            form_token="token",
        )
    assert error.value.description == message


def test_uninitialized_account_rejected_before_form_validation(app: Flask, monkeypatch: pytest.MonkeyPatch) -> None:
    account = make_account(status=AccountStatus.UNINITIALIZED)
    monkeypatch.setattr("controllers.console.wraps.current_account_with_tenant", lambda: (account, "tenant-1"))
    with app.test_request_context("/", method="POST", json={}), pytest.raises(AccountNotInitializedError):
        ConsoleHumanInputFormApi().post(form_token="token")
    with app.test_request_context("/"), pytest.raises(AccountNotInitializedError):
        ConsoleWorkflowEventsApi().get(workflow_run_id="missing")


def _persist_console_form(
    sqlite_session_factory: sessionmaker[Session],
    *,
    form_id: str,
    tenant_id: str,
    access_token: str,
    definition: FormDefinition,
) -> None:
    form = HumanInputForm(
        id=form_id,
        tenant_id=tenant_id,
        app_id="app-1",
        workflow_run_id=None,
        conversation_id=None,
        node_id="node-1",
        form_kind=HumanInputFormKind.DELIVERY_TEST,
        form_definition=definition.model_dump_json(),
        rendered_content=definition.rendered_content,
        created_at=datetime(2024, 1, 1, tzinfo=UTC),
        expiration_time=definition.expiration_time,
        status=HumanInputFormStatus.WAITING,
    )
    delivery = HumanInputDelivery(
        id=f"delivery-{form_id}",
        form_id=form_id,
        delivery_method_type=DeliveryMethodType.WEBAPP,
        channel_payload="{}",
    )
    recipient = HumanInputFormRecipient(
        id=f"recipient-{form_id}",
        form_id=form_id,
        delivery_id=delivery.id,
        recipient_type=RecipientType.CONSOLE,
        recipient_payload=json.dumps({"TYPE": RecipientType.CONSOLE}),
        access_token=access_token,
    )
    with sqlite_session_factory.begin() as session:
        session.add_all([form, delivery, recipient])


def test_get_form_definition_reads_real_form_via_session_factory(
    app: Flask,
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    expiration = datetime(2099, 1, 1, tzinfo=UTC)
    definition = FormDefinition(
        form_content="# Approve release",
        rendered_content="# Approve release",
        user_actions=[UserActionConfig(id="approve", title="Approve")],
        expiration_time=expiration,
    )
    _persist_console_form(
        sqlite_session_factory,
        form_id="form-get-1",
        tenant_id="tenant-1",
        access_token="console-get-token",
        definition=definition,
    )

    api = ConsoleHumanInputFormApi()
    handler = unwrap(api.get)

    with app.test_request_context("/console/api/form/human_input/console-get-token", method="GET"):
        response = handler(api, RequestContext("id", None, "user", "tenant-1"), form_token="console-get-token")

    parsed = FormDefinition.model_validate_json(response.get_data(as_text=True))
    assert parsed.form_content == "# Approve release"
    assert parsed.rendered_content == "# Approve release"
    assert parsed.expiration_time == expiration
    assert [action.id for action in parsed.user_actions] == ["approve"]

    with app.test_request_context("/console/api/form/human_input/console-get-token", method="GET"):
        with pytest.raises(NotFoundError):
            handler(api, RequestContext("id", None, "user", "tenant-other"), form_token="console-get-token")


def test_post_form_submits_real_form_via_session_factory(
    app: Flask,
    monkeypatch: pytest.MonkeyPatch,
    sqlite_session_factory: sessionmaker[Session],
) -> None:
    expiration = datetime(2099, 1, 1, tzinfo=UTC)
    definition = FormDefinition(
        form_content="# Confirm",
        rendered_content="# Confirm",
        user_actions=[UserActionConfig(id="approve", title="Approve")],
        expiration_time=expiration,
    )
    _persist_console_form(
        sqlite_session_factory,
        form_id="form-post-1",
        tenant_id="tenant-1",
        access_token="console-post-token",
        definition=definition,
    )

    api = ConsoleHumanInputFormApi()
    account = make_account(account_id="reviewer-1")
    apply_config_overrides(monkeypatch, LOGIN_DISABLED=True)
    for module in ("wraps", "flask_admission"):
        monkeypatch.setattr(f"controllers.console.{module}.current_account_with_tenant", lambda: (account, "tenant-1"))

    with app.test_request_context(
        "/console/api/form/human_input/console-post-token",
        method="POST",
        json={"inputs": {}, "action": "approve"},
    ):
        response = api.post(form_token="console-post-token")

    with (
        app.test_request_context("/", method="POST", json={"inputs": {}, "action": "approve"}),
        pytest.raises(FormSubmittedError) as duplicate,
    ):
        api.post(form_token="console-post-token")
    assert duplicate.value.description == "This form has already been submitted by another user, form_id=form-post-1"
    assert duplicate.value.code == 412
    assert response.get_json() == {}
    with sqlite_session_factory() as session:
        persisted = session.get(HumanInputForm, "form-post-1")
        assert persisted is not None
        assert persisted.status == HumanInputFormStatus.SUBMITTED
        assert persisted.selected_action_id == "approve"
        assert persisted.submission_user_id == account.id
