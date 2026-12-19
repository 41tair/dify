"""App settings must recheck the owner and visibility after request admission."""

from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from extensions.ext_application_services import ApplicationServices
from machinery.context import RequestContext
from services.errors.app import ConsoleAppNotFoundError
from tests.helpers.unit.model_factories import make_app
from tests.helpers.unit.repositories.app.console_visibility import UNADDRESSABLE_IN_WORKSPACE, MakeUnaddressable


@pytest.mark.parametrize("hide", [pytest.param(None, id="other-workspace"), *UNADDRESSABLE_IN_WORKSPACE])
def test_service_api_rejects_app_outside_console_scope(
    sqlite_session: Session, account_application_services: ApplicationServices, hide: MakeUnaddressable | None
) -> None:
    workspace_id, app_id = str(uuid4()), str(uuid4())
    context = RequestContext("read", None, str(uuid4()), workspace_id)
    app = make_app(app_id=app_id, tenant_id=str(uuid4()) if hide is None else workspace_id)
    sqlite_session.add(app)
    sqlite_session.flush()
    if hide is not None:
        hide(sqlite_session, app_id)
    sqlite_session.commit()

    with pytest.raises(ConsoleAppNotFoundError):
        account_application_services.app_settings.service_api(context, app_id)
