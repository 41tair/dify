"""Workspace-scoped API tool reads and atomic provider and label writes."""

from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from enums.tool import ToolProviderType
from libs.uuid_utils import filter_uuid_strings, uuid_value
from models.account import Account
from models.tools import ApiToolProvider
from repositories.tools.tool_labels import read_tool_labels, replace_tool_labels
from services.tools.api_contracts import ApiProviderRecord, ApiToolProviderNotFoundError


def _records(session: Session, tenant_id: str, name: str | None) -> list[ApiProviderRecord]:
    """Read one or all workspace providers and batch their labels before releasing the session."""
    statement = (
        select(ApiToolProvider, Account.name)
        .outerjoin(Account, Account.id == ApiToolProvider.user_id)
        .where(ApiToolProvider.tenant_id == tenant_id)
    )
    if name is not None:
        statement = statement.where(ApiToolProvider.name == name).limit(1)
    rows = session.execute(statement).all()
    labels = read_tool_labels(session, ToolProviderType.API, (row.id for row, _ in rows))
    return [
        ApiProviderRecord(
            id=row.id,
            tenant_id=row.tenant_id,
            user_id=row.user_id,
            name=row.name,
            icon=row.icon,
            schema=row.schema,
            schema_type=row.schema_type,
            description=row.description,
            tools_str=row.tools_str,
            credentials_str=row.credentials_str,
            privacy_policy=row.privacy_policy,
            custom_disclaimer=row.custom_disclaimer,
            author=author,
            labels=tuple(labels[row.id]),
        )
        for row, author in rows
    ]


def read_provider_icons(session: Session, tenant_id: str, provider_ids: Iterable[str]) -> dict[str, str]:
    """Batch only the public icons of the workspace's providers, skipping invalid and missing references."""
    ids = {value: uuid_value(value) for value in filter_uuid_strings(provider_ids)}
    if not ids:
        return {}
    icons = dict(
        session.execute(
            select(ApiToolProvider.id, ApiToolProvider.icon).where(
                ApiToolProvider.tenant_id == tenant_id, ApiToolProvider.id.in_(set(ids.values()))
            )
        )
        .tuples()
        .all()
    )
    return {raw: icons[key] for raw, key in ids.items() if key in icons}


def read_provider(session: Session, tenant_id: str, name: str) -> ApiProviderRecord | None:
    """Read a detached provider, preserving the migration caller's snapshot when passed its session."""
    return next(iter(_records(session, tenant_id, name)), None)


class ApiToolProviderRepository:
    def __init__(self, sessions: sessionmaker[Session]) -> None:
        """Keep the injected factory and acquire connections only for bounded operations."""
        self._sessions = sessions

    def get(self, tenant_id: str, name: str) -> ApiProviderRecord | None:
        """Read one named provider within the workspace, returning None when missing."""
        with self._sessions() as session:
            return read_provider(session, tenant_id, name)

    def list_providers(self, tenant_id: str) -> list[ApiProviderRecord]:
        """Detach workspace providers, authors and labels before cryptography and runtime work."""
        with self._sessions() as session:
            return _records(session, tenant_id, None)

    def save(self, provider: ApiProviderRecord, *, original: ApiProviderRecord | None) -> None:
        """Lock updates by tenant and ID. Reject stale credentials before committing settings and labels together."""
        try:
            with self._sessions.begin() as session:
                if original is None:
                    row = ApiToolProvider(
                        tenant_id=provider.tenant_id,
                        user_id=provider.user_id,
                        name=provider.name,
                        icon=provider.icon,
                        schema=provider.schema,
                        schema_type_str=provider.schema_type,
                        description=provider.description,
                        tools_str=provider.tools_str,
                        credentials_str=provider.credentials_str,
                        privacy_policy=provider.privacy_policy,
                        custom_disclaimer=provider.custom_disclaimer,
                    )
                    row.id = provider.id
                    session.add(row)
                else:
                    row = session.scalar(
                        select(ApiToolProvider)
                        .where(
                            ApiToolProvider.tenant_id == provider.tenant_id,
                            ApiToolProvider.id == provider.id,
                            ApiToolProvider.name == original.name,
                        )
                        .with_for_update()
                    )
                    if row is None:
                        raise ApiToolProviderNotFoundError(original.name, provider.tenant_id)
                    if row.credentials_str != original.credentials_str:
                        raise ValueError("API provider credentials changed. Reload and try again.")
                    row.name = provider.name
                    row.icon = provider.icon
                    row.schema = provider.schema
                    row.schema_type_str = provider.schema_type
                    row.description = provider.description
                    row.tools_str = provider.tools_str
                    row.credentials_str = provider.credentials_str
                    row.privacy_policy = provider.privacy_policy
                    row.custom_disclaimer = provider.custom_disclaimer
                session.flush()
                replace_tool_labels(session, provider.id, ToolProviderType.API, list(provider.labels))
        except IntegrityError as error:
            if self.get(provider.tenant_id, provider.name) is not None and (
                original is None or original.name != provider.name
            ):
                raise ValueError(f"provider {provider.name} already exists") from error
            raise

    def delete(self, tenant_id: str, name: str) -> bool:
        """Delete the scoped provider and its labels atomically, returning False when absent."""
        with self._sessions.begin() as session:
            row = session.scalar(
                select(ApiToolProvider)
                .where(ApiToolProvider.tenant_id == tenant_id, ApiToolProvider.name == name)
                .with_for_update()
            )
            if row is None:
                return False
            replace_tool_labels(session, row.id, ToolProviderType.API, [])
            session.delete(row)
            return True
