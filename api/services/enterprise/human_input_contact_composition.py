"""Enterprise-only composition for Human Input Contact capabilities."""

from sqlalchemy.orm import Session

from repositories.human_input_v2.sqlalchemy_contact_repository import (
    SQLAlchemyContactRepository,
)

from .human_input_contact_service import EnterpriseOrganizationContactReader


def build_enterprise_organization_contact_reader(session: Session) -> EnterpriseOrganizationContactReader:
    return EnterpriseOrganizationContactReader(SQLAlchemyContactRepository(session))


__all__ = ["build_enterprise_organization_contact_reader"]
