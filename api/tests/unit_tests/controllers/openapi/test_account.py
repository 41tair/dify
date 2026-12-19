"""User-scoped identity + session endpoints under /openapi/v1/account."""

import pytest
from flask import Flask
from pydantic import ValidationError
from sqlalchemy.orm import Session, sessionmaker

from constants.oauth_bearer import TokenType
from controllers.openapi._models import SessionListQuery, SessionListResponse
from controllers.openapi.account import AccountSessionsApi
from extensions.ext_application_services import ApplicationServices
from models.oauth import OAuthAccessToken
from tests.helpers.unit.controllers.openapi.auth._world import account_subject, make_admission, make_auth, seed_token
from tests.unit_tests.controllers.openapi.conftest import AdmittedWorld, openapi_handler


@pytest.mark.parametrize("foreign", [True, False], ids=["foreign", "malformed"])
def test_revoke_by_id_hides_a_session_the_caller_does_not_own(
    admitted_bearer: AdmittedWorld, sqlite_session_factory: sessionmaker[Session], foreign: bool
) -> None:
    """A foreign device session and a malformed ID return the same 404. The token stays live."""
    auth = make_auth(TokenType.OAUTH_ACCOUNT)
    seed_token(sqlite_session_factory, auth)
    session_id = str(auth.token_id) if foreign else "not-a-uuid"
    response = admitted_bearer.client.delete(
        f"/openapi/v1/account/sessions/{session_id}", headers=admitted_bearer.headers
    )
    assert response.status_code == 404
    assert response.get_json()["message"] == "session not found"
    with sqlite_session_factory() as session:
        token = session.get(OAuthAccessToken, str(auth.token_id))
        assert token is not None
        assert token.revoked_at is None


def test_sessions_list_valid_query_parses_page_and_limit(
    app: Flask, account_application_services: ApplicationServices
) -> None:
    """An account without sessions receives an empty page with the requested bounds."""
    app.extensions["application_services"] = account_application_services
    with app.test_request_context("/openapi/v1/account/sessions?page=2&limit=5"):
        result = openapi_handler(AccountSessionsApi.get)(
            AccountSessionsApi(), make_admission(account_subject()).identity, query=SessionListQuery(page=2, limit=5)
        )
    assert isinstance(result, SessionListResponse)
    assert result.page == 2
    assert result.limit == 5
    assert result.total == 0
    assert result.data == []


@pytest.mark.parametrize(
    "params",
    [
        {"page": "0"},
        {"limit": "0"},
        {"limit": "999"},
        {"foo": "bar"},
    ],
)
def test_session_list_query_rejects_out_of_bounds(params: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        SessionListQuery.model_validate(params)
