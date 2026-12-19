"""Coordinate model configuration writes, including creation of the first record."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from models.account import Tenant


def lock_model_settings(session: Session, tenant_id: str) -> None:
    # Locking child rows alone does not serialize replacements of an empty collection.
    session.scalar(select(Tenant.id).where(Tenant.id == tenant_id).with_for_update())
