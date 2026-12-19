"""Keep detached Flask-Login models private to the framework and ORM handler adapters."""

from dataclasses import dataclass

from werkzeug.exceptions import NotFound, Unauthorized

from enums.account import AccountStatus, TenantAccountRole
from extensions.ext_application_services import application_services
from models.account import Account
from models.enums import EndUserType
from models.model import EndUser

type Caller = Account | EndUser


@dataclass(frozen=True, slots=True)
class Login:
    """A resolved Flask login. Its account membership is read in the same short session as the account."""

    user: Caller

    @property
    def interface_language(self) -> str | None:
        """Read the UI language already loaded with a workspace account."""
        return self.user.interface_language if isinstance(self.user, Account) else None

    @property
    def caller_id(self) -> str:
        """Read the detached account or end-user ID without accessing relationships."""
        return self.user.id

    @classmethod
    def account(cls, account_id: str, *, workspace_id: str | None) -> "Login":
        """Require a live account even for discovery. Hide scoped membership when an account becomes inactive."""
        account = application_services().accounts.identity.get_account_by_id(account_id, workspace_id=workspace_id)
        if account is None:
            raise Unauthorized("account not found")
        if account.status != AccountStatus.ACTIVE:
            if workspace_id is not None:
                raise NotFound("workspace not found")
            raise Unauthorized("account not found")
        return cls(account)

    @classmethod
    def end_user(cls, *, tenant_id: str, app_id: str, user_id: str) -> "Login":
        """Find or create a user only for an authorized app, propagating provisioning failures."""
        return cls(
            application_services().app_scoped_end_users.commands.get_or_create_end_user_by_type(
                EndUserType.OPENAPI, tenant_id=tenant_id, app_id=app_id, user_id=user_id
            )
        )

    def workspace_role(self, workspace_id: str) -> TenantAccountRole:
        """Return an active account's bound role. Hide missing, inactive or unrelated memberships with 404."""
        user = self.user
        if not isinstance(user, Account):
            raise NotFound("workspace not found")
        if user.current_tenant_id != workspace_id or user.role is None:
            raise NotFound("workspace not found")
        return user.role
