"""Materialize one published workflow and its caller for direct tool invocation."""

from sqlalchemy import and_, select
from sqlalchemy.orm import Session, sessionmaker

from models.account import Account, Tenant
from models.model import App, EndUser
from models.workflow import Workflow


def _read_tool_actor(session: Session, *, tenant_id: str, user_id: str) -> Account | EndUser | None:
    """Resolve only workspace members or end users of the invoking workspace."""
    tenant = session.get(Tenant, tenant_id)
    if tenant is None:
        return None
    account = session.get(Account, user_id)
    if account is not None:
        account.set_current_tenant_with_session(tenant, session=session)
        return account if account.current_tenant_id == tenant.id else None
    return session.scalar(select(EndUser).where(EndUser.id == user_id, EndUser.tenant_id == tenant_id))


def read_workflow_tool_invocation(
    sessions: sessionmaker[Session], *, tenant_id: str, app_id: str, workflow_id: str, version: str, user_id: str
) -> tuple[App, Workflow, Account | EndUser | None]:
    """Load the exact snapshot selected by the tool and close the session before generation."""
    with sessions() as session:
        row = session.execute(
            select(App, Workflow)
            .outerjoin(
                Workflow,
                and_(
                    Workflow.id == workflow_id,
                    Workflow.app_id == App.id,
                    Workflow.tenant_id == App.tenant_id,
                    Workflow.version == version,
                    Workflow.version != Workflow.VERSION_DRAFT,
                ),
            )
            .where(App.id == app_id, App.tenant_id == tenant_id)
        ).one_or_none()
        if row is None:
            raise ValueError("app not found")
        app, workflow = row
        if workflow is None:
            raise ValueError("workflow not found or not published")
        return app, workflow, _read_tool_actor(session, tenant_id=tenant_id, user_id=user_id)
