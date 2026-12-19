"""Scope-checked queries for the original workflow or delivery-test creator."""

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from models.account import Account, Tenant, TenantAccountJoin
from models.enums import CreatorUserRole
from models.model import App, EndUser
from services.entities.upload_file import FileUploadActor


class SQLAlchemyFileUploadRepository:
    def __init__(self, session_factory: sessionmaker[Session], *, require_tenant: bool) -> None:
        """V1 additionally requires the workspace row itself when resolving account memberships."""
        self._session_factory = session_factory
        self._require_tenant = require_tenant

    def get_upload_owner(
        self, *, tenant_id: str, app_id: str, owner_id: str, owner_role: CreatorUserRole
    ) -> FileUploadActor | None:
        """Return a scoped file actor without retaining the run or a database model."""
        with self._session_factory() as session:
            if owner_role == CreatorUserRole.END_USER:
                identity = session.scalar(
                    select(EndUser.id).where(
                        EndUser.id == owner_id, EndUser.tenant_id == tenant_id, EndUser.app_id == app_id
                    )
                )
            elif owner_role == CreatorUserRole.ACCOUNT:
                return self._account(session, tenant_id, owner_id)
            else:
                return None
            return FileUploadActor(id=identity, creator_role=owner_role) if identity is not None else None

    def _account(self, session: Session, tenant_id: str, owner_id: str) -> FileUploadActor | None:
        """Require current membership when a workflow or test app is owned by an account."""
        query = (
            select(Account.id)
            .join(TenantAccountJoin, TenantAccountJoin.account_id == Account.id)
            .where(Account.id == owner_id, TenantAccountJoin.tenant_id == tenant_id)
        )
        if self._require_tenant:
            query = query.join(Tenant, Tenant.id == TenantAccountJoin.tenant_id)
        identity = session.scalar(query)
        return FileUploadActor(id=identity, creator_role=CreatorUserRole.ACCOUNT) if identity is not None else None

    def get_delivery_test_upload_owner(self, *, tenant_id: str, app_id: str) -> FileUploadActor | None:
        """For a runless delivery test, only the owning app creator may receive uploads."""
        with self._session_factory() as session:
            creator = session.scalar(select(App.created_by).where(App.id == app_id, App.tenant_id == tenant_id))
            return self._account(session, tenant_id, creator) if creator is not None else None
