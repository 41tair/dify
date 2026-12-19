from urllib.parse import parse_qs, urlsplit

import pytest

from services.account.login_redirects import LoginRedirects
from services.entities.account_login_entities import LoginMode

CONSOLE = "https://console.example.com/console"
WEB = "https://apps.example.com/web"


def test_personal_portal_login_falls_back_to_configured_console_base_path() -> None:
    redirects = LoginRedirects(app_web_url="", console_web_url=CONSOLE)
    assert redirects.portal("/my-apps", pkce=False) == f"{CONSOLE}/my-apps"


@pytest.mark.parametrize("prefix", ["", "/console"])
def test_end_user_oauth_resumes_relative_signin_on_console(prefix: str) -> None:
    redirects = LoginRedirects(app_web_url=WEB, console_web_url=CONSOLE)
    path = "/signin?is_end_user=1&redirect_url=%2Fmy-apps"
    destination = redirects.callback(LoginMode.END_USER, f"{prefix}{path}")
    assert destination.target == f"{CONSOLE}{path}"
    assert destination.retry("try again") == f"{CONSOLE}{path}&message=try+again"
    assert not destination.issue_portal_session


def test_retry_replaces_previous_error_without_reencoding_app_target() -> None:
    redirects = LoginRedirects(app_web_url=WEB, console_web_url=CONSOLE)
    target = "/signin?message=old&redirect_url=%2Fmy-apps%3Fmessage%3Dkeep#next"
    destination = redirects.callback(LoginMode.END_USER, target)
    assert destination.retry("try again") == (
        f"{CONSOLE}/signin?redirect_url=%2Fmy-apps%3Fmessage%3Dkeep&message=try+again#next"
    )


def test_portal_pkce_cannot_return_to_a_legacy_console_portal() -> None:
    redirects = LoginRedirects(app_web_url=WEB, console_web_url=CONSOLE)
    legacy = f"{CONSOLE}/my-apps"
    assert redirects.portal(legacy, pkce=False) == legacy
    with pytest.raises(ValueError, match="Invalid personal portal login target"):
        redirects.oauth_start(LoginMode.END_USER, legacy, "v" * 43)


def test_portal_challenge_keeps_relative_target_across_oauth_retry() -> None:
    redirects = LoginRedirects(app_web_url=WEB, console_web_url=CONSOLE)
    target = redirects.oauth_start(LoginMode.END_USER, f"{WEB}/connections?tab=all#first", "v" * 43)
    destination = redirects.callback(LoginMode.END_USER, target)
    retry = urlsplit(destination.retry("denied"))
    assert (retry.netloc, retry.path) == ("console.example.com", "/console/signin")
    assert parse_qs(retry.query) == {
        "message": ["denied"],
        "is_end_user": ["1"],
        "redirect_url": ["/connections?tab=all#first"],
        "code_challenge": ["v" * 43],
    }
    assert not destination.issue_portal_session
