"""Bearer admission must reject malformed credentials before charging the per-token budget."""

import pytest
from flask import Flask

from constants.oauth_bearer import TokenType
from controllers.common.bearer_rate_limit import _BearerRateLimited
from controllers.openapi.auth import bearer
from extensions.ext_application_services import ApplicationServices
from tests.helpers.unit.controllers.openapi.auth._world import unlimited_bearers


def test_every_token_type_has_an_authenticator() -> None:
    """Every recognized prefix must have a verifier once the limit check passes."""
    assert set(bearer._AUTHENTICATORS) == set(TokenType)


@pytest.mark.parametrize("header", ["", "Basic invalid", "Bearer", "Bearer   "])
# spec: openapi-auth/bearer-scheme-required
def test_missing_bearer_does_not_spend_rate_limit(
    openapi_app: Flask, monkeypatch: pytest.MonkeyPatch, header: str
) -> None:
    """Absent, empty and non-bearer credentials fail before the limiter or handler runs."""
    counted: list[str] = []
    monkeypatch.setattr(bearer, "enforce_bearer_rate_limit", counted.append)
    response = openapi_app.test_client().get("/openapi/v1/account", headers={"Authorization": header})

    assert response.status_code == 401
    assert response.get_json()["message"] == "bearer required"
    assert counted == []


@pytest.mark.parametrize("prefix", [prefix for kind in TokenType for prefix in kind.prefixes])
# spec: openapi-auth/per-credential-rate-limit
def test_over_limit_credentials_stop_before_verification(
    openapi_app: Flask, monkeypatch: pytest.MonkeyPatch, prefix: str
) -> None:
    """Even an unissued token of a recognized kind must hit the limiter before verification."""
    token = f"{prefix}unissued"

    def deny(value: str) -> None:
        assert value == token
        raise _BearerRateLimited(7)

    monkeypatch.setattr(bearer, "enforce_bearer_rate_limit", deny)
    response = openapi_app.test_client().get("/openapi/v1/account", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 429
    assert response.get_json()["code"] == "too_many_requests"
    assert response.headers["Retry-After"] == "7"


@pytest.mark.parametrize("credential", ["unknown", "dpat_invalid", "sk-invalid", "dfoa_bad", "dfoe_bad", "dfok_bad"])
# spec: openapi-auth/one-rejection-for-every-invalid-credential
def test_all_invalid_credentials_have_one_wire_response(
    openapi_app: Flask,
    account_application_services: ApplicationServices,
    monkeypatch: pytest.MonkeyPatch,
    credential: str,
) -> None:
    """A rejected token must not reveal its kind or rejection reason to the client."""
    openapi_app.extensions["application_services"] = account_application_services
    unlimited_bearers(monkeypatch)
    response = openapi_app.test_client().get("/openapi/v1/account", headers={"Authorization": f"Bearer {credential}"})
    assert response.status_code == 401
    assert response.get_json() == {"code": "unauthorized", "message": "invalid bearer", "status": 401}
