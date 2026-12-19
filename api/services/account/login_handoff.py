"""Console Account session reuse and OAuth handoff to the WebApp."""

from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field, replace

from services.account.login_redirects import LoginRedirects, OAuthReturn
from services.account.login_service import ConsoleAuthenticationService
from services.account.oauth_service import AccountOAuthService
from services.account_errors import InvalidRefreshTokenError
from services.entities.account_entities import AccountSessionTokens
from services.entities.account_login_entities import LoginMode, PortalLoginTarget
from services.entities.account_oauth_entities import OAuthCallbackCommand
from services.web_login_handoff import WebLoginHandoffService, WebLoginSession, WebLoginTarget
from services.web_passport_service import WebPassportUnauthorizedError


@dataclass(frozen=True, slots=True)
class LoginHandoffResult:
    """Keep private credentials separate from the public destination and one-use grant."""

    redirect_url: str = field(repr=False)
    login_code: str | None = field(default=None, repr=False)
    tokens: AccountSessionTokens | None = field(default=None, repr=False)
    personal_session: WebLoginSession | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class ConsoleLoginHandoff:
    authentication: ConsoleAuthenticationService
    oauth: AccountOAuthService
    web: WebLoginHandoffService
    redirects: Callable[[], LoginRedirects]

    def reuse(
        self,
        *,
        target: WebLoginTarget | PortalLoginTarget,
        access_token: str | None,
        refresh_token: str | None,
    ) -> LoginHandoffResult | None:
        """Validate the destination even for anonymous requests, then try access before refresh.

        Only invalid credentials allow fallback. Storage and policy failures propagate.
        Rotated tokens are returned only after the WebApp handoff succeeds.
        """
        if isinstance(target, WebLoginTarget):
            self.web.validate_target(target)
        else:
            portal = self.redirects().portal(target.redirect_url, pkce=target.code_challenge is not None)

        def establish(token: str) -> LoginHandoffResult:
            """Issue a single App callback, portal code, or legacy personal session."""
            if isinstance(target, WebLoginTarget):
                return LoginHandoffResult(redirect_url=self.web.authorize(target, token))
            if target.code_challenge is not None:
                code = self.web.authorize_portal(access_token=token, code_challenge=target.code_challenge)
                return LoginHandoffResult(redirect_url=portal, login_code=code)
            return LoginHandoffResult(redirect_url=portal, personal_session=self.web.personal_session(token))

        if access_token:
            with suppress(WebPassportUnauthorizedError):
                return establish(access_token)
        if refresh_token:
            with suppress(InvalidRefreshTokenError, WebPassportUnauthorizedError):
                tokens = self.authentication.refresh(refresh_token, mode=LoginMode.END_USER)
                return replace(establish(tokens.access_token), tokens=tokens)
        return None

    def complete_oauth(self, command: OAuthCallbackCommand, *, destination: OAuthReturn) -> LoginHandoffResult:
        """Complete provider login and create a WebApp session only for a direct portal return."""
        result = self.oauth.complete_authorization(command)
        target = destination.success(result)
        session = self.web.personal_session(result.tokens.access_token) if destination.issue_portal_session else None
        return LoginHandoffResult(redirect_url=target, tokens=result.tokens, personal_session=session)
