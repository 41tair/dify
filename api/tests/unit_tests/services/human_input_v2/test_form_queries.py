"""Storage selection, ownership and error precedence at the Human Input read boundary."""

from dataclasses import dataclass, replace
from datetime import datetime

import pytest
from pydantic import BaseModel

from domain.human_input.recipients import RecipientType
from domain.human_input_v2.values import AccountId
from extensions.ext_application_services import ApplicationServices
from machinery.context import AppRequestContext
from services.human_input_v2.form_contracts import ForeignConsoleFormError, FormSurfaceMismatchError
from services.human_input_v2.form_errors import FormStateError, HumanInputFormError, HumanInputFormErrorCode
from services.human_input_v2.form_queries import FormQueries

OWNER = AppRequestContext(tenant_id="tenant", app_id="app")


class Definition(BaseModel):
    rendered_content: str = "review"


@dataclass(frozen=True)
class Record:
    recipient_type: RecipientType | None
    tenant_id: str = "tenant"
    app_id: str = "app"
    id: str = "form"
    submitted: bool = False
    expiration_time: datetime = datetime(2000, 1, 1)

    def get_definition(self) -> Definition:
        return Definition()


@dataclass
class Records:
    record: Record

    def get_form_by_token(self, form_token: str) -> Record:
        assert form_token == "token"
        return self.record

    def resolve_form_inputs(self, form: Record) -> list[BaseModel]:
        assert form is self.record
        return []

    def ensure_form_active(self, form: Record) -> None:
        raise FormStateError(HumanInputFormErrorCode.EXPIRED, form_id=form.id)


@pytest.mark.parametrize("recipient", [RecipientType.CONSOLE, RecipientType.BACKSTAGE])
def test_console_allows_expired_previews_but_hides_submission_from_foreign_tenant(
    application_service_graph: ApplicationServices, recipient: RecipientType
) -> None:
    services = application_service_graph.human_input_forms
    records = Records(Record(recipient))
    queries = FormQueries(records, services.frozen, services.site, services.bootstrap)
    assert queries.console("tenant", "token").payload == {"rendered_content": "review", "inputs": []}
    records.record = replace(records.record, submitted=True)
    with pytest.raises(ForeignConsoleFormError):
        queries.console("another", "token")
    with pytest.raises(FormStateError) as error:
        queries.console("tenant", "token")
    assert error.value.code is HumanInputFormErrorCode.ALREADY_SUBMITTED
    assert error.value.form_id == "form"


@pytest.mark.parametrize("recipient", [None, RecipientType.EMAIL_MEMBER, RecipientType.STANDALONE_WEB_APP])
def test_console_hides_non_console_recipients_even_after_submission(
    application_service_graph: ApplicationServices, recipient: RecipientType | None
) -> None:
    services = application_service_graph.human_input_forms
    queries = FormQueries(
        Records(Record(recipient, submitted=True)), services.frozen, services.site, services.bootstrap
    )
    with pytest.raises(HumanInputFormError) as error:
        queries.console("tenant", "token")
    assert error.value.code is HumanInputFormErrorCode.NOT_FOUND
    assert error.value.form_id is None


@pytest.mark.parametrize(
    "owner", [AppRequestContext(tenant_id="other", app_id="app"), AppRequestContext(tenant_id="tenant", app_id="other")]
)
def test_foreign_legacy_token_cannot_fall_through_to_v2_or_disclose_its_surface(
    application_service_graph: ApplicationServices, owner: AppRequestContext
) -> None:
    services = application_service_graph.human_input_forms
    queries = FormQueries(Records(Record(RecipientType.CONSOLE)), services.frozen, services.site, services.bootstrap)
    queries.check_openapi_surface(owner, "token")
    with pytest.raises(HumanInputFormError) as error:
        queries.openapi(owner, "token", AccountId("account"), None)
    assert error.value.code is HumanInputFormErrorCode.NOT_FOUND
    with pytest.raises(HumanInputFormError) as error:
        queries.service_api(owner, "token", None)
    assert error.value.code is HumanInputFormErrorCode.NOT_FOUND
    with pytest.raises(FormSurfaceMismatchError):
        queries.check_openapi_surface(OWNER, "token")
    with pytest.raises(HumanInputFormError) as error:
        queries.service_api(OWNER, "token", None)
    assert error.value.code is HumanInputFormErrorCode.NOT_FOUND


def test_expired_legacy_form_never_falls_through_to_a_frozen_delivery(
    application_service_graph: ApplicationServices,
) -> None:
    services = application_service_graph.human_input_forms
    records = Records(Record(RecipientType.STANDALONE_WEB_APP))
    queries = FormQueries(records, services.frozen, services.site, services.bootstrap)
    with pytest.raises(FormStateError, match="expired"):
        queries.service_api(OWNER, "token", None)
    with pytest.raises(FormStateError, match="expired"):
        queries.openapi(OWNER, "token", AccountId("account"), None)
