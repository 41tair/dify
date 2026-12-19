"""Dispatch verified identities by subject without touching request or persistence state."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import ClassVar, Final

from constants.oauth_bearer import Scope, SubjectType
from enums import WebAppAccessMode
from enums.creator import CreatorUserRole
from services.openapi.identity import AuthContext


@dataclass(frozen=True, slots=True)
class Subject:
    """A route-facing view of a verified identity. Caller loading belongs to the admission loaders."""

    auth: AuthContext
    subject_type: ClassVar[SubjectType]
    caller_role: ClassVar[CreatorUserRole]
    webapp_modes: ClassVar[frozenset[WebAppAccessMode]]

    @property
    def account_id(self) -> uuid.UUID | None:
        return self.auth.account_id

    @property
    def client_id(self) -> str | None:
        return self.auth.client_id

    @property
    def token_id(self) -> uuid.UUID:
        return self.auth.token_id

    @property
    def scopes(self) -> frozenset[Scope]:
        return self.auth.scopes

    def mounts_caller(self, *, app_scoped: bool) -> bool:
        """Accounts mount on every route. Machine and SSO callers exist only within an app."""
        return self.caller_role is CreatorUserRole.ACCOUNT or app_scoped


class AccountSubject(Subject):
    subject_type = SubjectType.ACCOUNT
    caller_role = CreatorUserRole.ACCOUNT
    webapp_modes = frozenset(
        {
            WebAppAccessMode.PUBLIC,
            WebAppAccessMode.SSO_VERIFIED,
            WebAppAccessMode.PRIVATE_ALL,
            WebAppAccessMode.PRIVATE,
        }
    )


class ExternalSsoSubject(Subject):
    subject_type = SubjectType.EXTERNAL_SSO
    caller_role = CreatorUserRole.END_USER
    webapp_modes = frozenset(
        {
            WebAppAccessMode.PUBLIC,
            WebAppAccessMode.SSO_VERIFIED,
        }
    )


class ResourceAccessSubject(Subject):
    subject_type = SubjectType.RESOURCE_ACCESS
    caller_role = CreatorUserRole.END_USER
    webapp_modes = frozenset[WebAppAccessMode]()


_SUBJECT_CLASSES: Final[dict[SubjectType, type[Subject]]] = {
    cls.subject_type: cls for cls in (AccountSubject, ExternalSsoSubject, ResourceAccessSubject)
}


def subject_from_auth(auth: AuthContext) -> Subject:
    """Select the pipeline subject from the verified token kind without resolving an ORM caller."""
    return _SUBJECT_CLASSES[auth.subject_type](auth)
