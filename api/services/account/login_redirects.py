"""Trusted Console and WebApp destinations for Account login."""

from dataclasses import dataclass
from urllib.parse import unquote_plus, urlencode, urlsplit, urlunsplit

from services.entities.account_login_entities import LoginMode
from services.entities.account_oauth_entities import OAuthCallbackResult, OAuthInvitationResult
from services.web_login_redirect import (
    resolve_console_login_redirect,
    resolve_personal_login_redirect,
    resolve_web_portal_login_redirect,
)


def _with_oauth_result(url: str, **params: str) -> str:
    """Replace stale result keys without re-encoding the handoff or fragment."""
    parsed = urlsplit(url)
    fields = [item for item in parsed.query.split("&") if item and unquote_plus(item.partition("=")[0]) not in params]
    fields.append(urlencode(params))
    return urlunsplit(parsed._replace(query="&".join(fields)))


@dataclass(frozen=True, slots=True)
class OAuthReturn:
    """A validated callback destination and the context needed to retry sign-in."""

    console_url: str
    target: str
    mode: LoginMode
    resume_signin: bool
    explicit_redirect: bool
    issue_portal_session: bool

    def success(self, result: OAuthCallbackResult) -> str:
        """Continue an invitation or preserve the registration outcome on Console redirects."""
        if self.mode == LoginMode.END_USER and not self.resume_signin:
            return self.target
        if isinstance(result, OAuthInvitationResult):
            query = urlencode({"invite_token": result.invite_token})
            return f"{self.console_url.rstrip('/')}/signin/invite-settings?{query}"
        return _with_oauth_result(self.target, oauth_new_user=str(result.oauth_new_user).lower())

    def retry(self, message: str, **params: str) -> str:
        """Keep retries on Console while retaining the validated App or portal context."""
        if self.resume_signin:
            return _with_oauth_result(self.target, message=message)
        if self.mode == LoginMode.END_USER:
            params = {"is_end_user": "1", "redirect_url": self.target}
        elif self.explicit_redirect:
            params["redirect_url"] = self.target
        query = urlencode({"message": message, **params})
        return f"{self.console_url.rstrip('/')}/signin?{query}"


@dataclass(frozen=True, slots=True)
class LoginRedirects:
    """Resolve untrusted return addresses against configured frontend bases."""

    app_web_url: str
    console_web_url: str

    def _personal_target(self, redirect_url: str | None) -> str | None:
        """Allow legacy explicit Console destinations only on personal portal routes."""
        return resolve_personal_login_redirect(
            redirect_url, app_web_url=self.app_web_url, console_web_url=self.console_web_url
        )

    def portal(self, redirect_url: str | None, *, pkce: bool) -> str:
        """Require the WebApp origin for PKCE before attempting to issue a grant."""
        target = (
            resolve_web_portal_login_redirect(redirect_url, webapp_url=self.app_web_url or self.console_web_url)
            if pkce
            else self._personal_target(redirect_url)
        )
        if target is None:
            raise ValueError("Invalid personal portal login target.")
        return target

    def oauth_start(self, mode: LoginMode, redirect_url: str | None, code_challenge: str | None) -> str | None:
        """Bind only the challenge and a safe relative portal route to signed OAuth state."""
        redirect_url = redirect_url or None
        if code_challenge is None:
            if mode == LoginMode.END_USER:
                return self.callback(mode, redirect_url).target
            return redirect_url
        if mode != LoginMode.END_USER:
            raise ValueError("A portal login challenge requires End User mode.")
        portal = urlsplit(self.portal(redirect_url, pkce=True))
        prefix = urlsplit(self.app_web_url or self.console_web_url).path.rstrip("/")
        route = portal.path.removeprefix(prefix)
        params = urlencode(
            {
                "is_end_user": "1",
                "redirect_url": urlunsplit(("", "", route, portal.query, portal.fragment)),
                "code_challenge": code_challenge,
            }
        )
        return f"{self.console_web_url.rstrip('/')}/signin?{params}"

    def callback(self, mode: LoginMode, redirect_url: str | None) -> OAuthReturn:
        """Revalidate signed or legacy state before navigating or creating a portal session."""
        console = (
            resolve_console_login_redirect(redirect_url, console_web_url=self.console_web_url) if redirect_url else None
        )
        resume = False
        issue_session = False
        target = console or self.console_web_url or "/"
        if mode == LoginMode.END_USER:
            prefix = urlsplit(self.console_web_url).path.rstrip("/")
            resume = console is not None and urlsplit(console).path == f"{prefix}/signin"
            if not resume:
                target = self._personal_target(redirect_url) or self._personal_target(None) or "/my-apps"
                issue_session = self._personal_target(target) is not None
        return OAuthReturn(
            console_url=self.console_web_url,
            target=target,
            mode=mode,
            resume_signin=resume,
            explicit_redirect=bool(redirect_url),
            issue_portal_session=issue_session,
        )
