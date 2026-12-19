"""Short, scoped transactions for built-in tool credentials."""

from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from core.helper.name_generator import generate_incremental_name
from models.tools import BuiltinToolProvider
from services.credentials.query import ToolRuntimeCredential
from services.tools.builtin_contracts import CredentialWriteError, NewToolCredential


class BuiltinCredentialRepository:
    def __init__(self, session_factory: sessionmaker[Session], creation_lock: Callable[[str], AbstractContextManager]):
        self._sessions = session_factory
        self._creation_lock = creation_lock

    @contextmanager
    def _write(self) -> Generator[Session]:
        """Keep SQL and bound credential values out of user-visible errors, including commit failures."""
        try:
            with self._sessions.begin() as session:
                yield session
        except SQLAlchemyError:
            raise CredentialWriteError("Failed to save the tool credential.") from None

    def create(self, value: NewToolCredential, *, limit: int) -> str:
        """Serialize count and name selection per workspace provider until commit."""
        key = f"builtin_tool_provider_create_lock:{value.tenant_id}_{value.provider}"
        with self._creation_lock(key), self._write() as session:
            names = session.scalars(
                select(BuiltinToolProvider.name)
                .where(BuiltinToolProvider.tenant_id == value.tenant_id, BuiltinToolProvider.provider == value.provider)
                .limit(limit)
            ).all()
            if len(names) >= limit:
                raise ValueError(f"you have reached the maximum number of providers for {value.provider}")
            if value.name and value.name in names:
                raise ValueError(f"the credential name '{value.name}' is already used")
            name = value.name or generate_incremental_name(names, value.credential_type.get_name())
            row = BuiltinToolProvider(
                tenant_id=value.tenant_id,
                user_id=value.user_id,
                provider=value.provider,
                name=name,
                encrypted_credentials=value.encrypted_credentials,
                credential_type=value.credential_type,
                expires_at=value.expires_at,
                visibility=value.visibility,
            )
            session.add(row)
            session.flush()
            return row.id

    @staticmethod
    def _target(session: Session, stored: ToolRuntimeCredential) -> BuiltinToolProvider:
        """Recheck identity after external I/O and lock the row until commit."""
        row = session.scalar(
            select(BuiltinToolProvider)
            .where(
                BuiltinToolProvider.tenant_id == stored.workspace_id,
                BuiltinToolProvider.provider == stored.provider,
                BuiltinToolProvider.id == stored.id,
                BuiltinToolProvider.credential_type == stored.credential_type,
            )
            .with_for_update()
        )
        if row is None:
            raise ValueError(f"you have not added provider {stored.provider}")
        return row

    def update(self, stored: ToolRuntimeCredential, *, name: str | None, ciphertext: str | None) -> None:
        """Reject stale rotations and duplicate names without changing credential visibility."""
        with self._write() as session:
            row = self._target(session, stored)
            if ciphertext is not None:
                if row.encrypted_credentials != stored.encrypted_credentials:
                    raise ValueError("credential changed during validation")
                row.encrypted_credentials = ciphertext
            if name and name != row.name:
                duplicate = session.scalar(
                    select(BuiltinToolProvider.id).where(
                        BuiltinToolProvider.tenant_id == stored.workspace_id,
                        BuiltinToolProvider.provider == stored.provider,
                        BuiltinToolProvider.name == name,
                    )
                )
                if duplicate:
                    raise ValueError(f"the credential name '{name}' is already used")
                row.name = name

    def delete(self, stored: ToolRuntimeCredential) -> None:
        """Delete only the resolved workspace provider credential."""
        with self._write() as session:
            session.delete(self._target(session, stored))

    def set_default(self, stored: ToolRuntimeCredential) -> None:
        """Lock the provider rows in a stable order and select exactly one default."""
        with self._write() as session:
            rows = session.scalars(
                select(BuiltinToolProvider)
                .where(
                    BuiltinToolProvider.tenant_id == stored.workspace_id,
                    BuiltinToolProvider.provider == stored.provider,
                )
                .order_by(BuiltinToolProvider.id)
                .with_for_update()
            ).all()
            if not any(row.id == stored.id for row in rows):
                raise ValueError("provider not found")
            for row in rows:
                row.is_default = row.id == stored.id
