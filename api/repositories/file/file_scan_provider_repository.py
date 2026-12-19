"""Short tenant-scoped transactions for file scanner connections."""

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from libs.datetime_utils import naive_utc_now
from models.file_scan import FileScanPolicy, FileScanProvider, FileScanProviderStatus
from services.file_scan.errors import FileScanProviderInUseError, FileScanProviderNotFoundError, FileScanValidationError
from services.file_scan.provider_service import ScannerConnection, StoredProvider


def _connection(row: FileScanProvider) -> ScannerConnection:
    """Copy settings from a tenant-scoped row while its owning session is open."""
    return ScannerConnection(row.name, row.provider_type, dict(row.config or {}), row.encrypted_credentials)


def _record(row: FileScanProvider, *, policy_count: int) -> StoredProvider:
    """Materialize a provider and its enabled policy count without retaining ORM state."""
    return StoredProvider(
        id=row.id,
        connection=_connection(row),
        status=str(row.status),
        last_error=row.last_error,
        last_tested_at=row.last_tested_at,
        created_at=row.created_at,
        policy_count=policy_count,
    )


class FileScanProviderRepository:
    def __init__(self, sessions: sessionmaker[Session]) -> None:
        """Keep a factory only. Each operation owns a short transaction."""
        self._session_maker = sessions

    def list_providers(self, tenant_id: str) -> list[StoredProvider]:
        """Read ordered workspace connections and count only active policy references."""
        with self._session_maker() as session:
            rows = session.scalars(
                select(FileScanProvider)
                .where(FileScanProvider.tenant_id == tenant_id)
                .order_by(FileScanProvider.created_at, FileScanProvider.id)
            ).all()
            counts = {
                provider_id: count
                for provider_id, count in session.execute(
                    select(FileScanPolicy.provider_id, func.count())
                    .where(
                        FileScanPolicy.tenant_id == tenant_id,
                        FileScanPolicy.provider_id.is_not(None),
                        FileScanPolicy.enabled.is_(True),
                    )
                    .group_by(FileScanPolicy.provider_id)
                )
                if provider_id is not None
            }
            return [_record(row, policy_count=counts.get(row.id, 0)) for row in rows]

    def get(self, tenant_id: str, provider_id: str) -> ScannerConnection:
        """Read one workspace's settings before any network or credential operations."""
        with self._session_maker() as session:
            return _connection(_row(session, tenant_id, provider_id, lock=False))

    def create(self, tenant_id: str, account_id: str | None, connection: ScannerConnection) -> StoredProvider:
        """Persist the checked connection, translating a duplicate workspace name to a validation failure."""
        with self._session_maker() as session:
            row = FileScanProvider(
                tenant_id=tenant_id,
                name=connection.name,
                provider_type=connection.provider_type,
                config=connection.config,
                encrypted_credentials=connection.encrypted_credentials,
                last_tested_at=naive_utc_now(),
                created_by=account_id,
            )
            session.add(row)
            _commit_unique_name(session)
            return _record(row, policy_count=0)

    def save_check(
        self,
        tenant_id: str,
        provider_id: str,
        expected: ScannerConnection,
        *,
        replacement: ScannerConnection | None,
        error: str | None,
    ) -> StoredProvider:
        """Lock and compare the checked connection. Discard stale results if a concurrent edit won."""
        with self._session_maker() as session:
            row = _row(session, tenant_id, provider_id, lock=True)
            if _connection(row) == expected:
                if replacement is not None:
                    row.name = replacement.name
                    row.config = replacement.config
                    row.encrypted_credentials = replacement.encrypted_credentials
                row.status = FileScanProviderStatus.ACTIVE if error is None else FileScanProviderStatus.ERROR
                row.last_error = error
                row.last_tested_at = naive_utc_now()
                _commit_unique_name(session)
            return _record(row, policy_count=_policy_count(session, tenant_id, row.id))

    def delete(self, tenant_id: str, provider_id: str) -> None:
        """Remove the tenant's unused scanner and clear disabled references atomically."""
        with self._session_maker() as session:
            row = _row(session, tenant_id, provider_id, lock=True)
            if _policy_count(session, tenant_id, row.id):
                raise FileScanProviderInUseError(
                    "This scanner is in use by at least one knowledge base with file scanning turned on. "
                    "Turn scanning off or choose another scanner there first."
                )
            # A knowledge base with scanning turned off may still remember this scanner; forget it there.
            session.execute(
                update(FileScanPolicy)
                .where(FileScanPolicy.tenant_id == tenant_id, FileScanPolicy.provider_id == row.id)
                .values(provider_id=None)
            )
            session.delete(row)
            session.commit()


def _row(session: Session, tenant_id: str, provider_id: str, *, lock: bool) -> FileScanProvider:
    """Require the full tenant and provider key, locking only for an upcoming mutation."""
    statement = select(FileScanProvider).where(
        FileScanProvider.tenant_id == tenant_id, FileScanProvider.id == provider_id
    )
    row = session.scalar(statement.with_for_update() if lock else statement)
    if row is None:
        raise FileScanProviderNotFoundError("The scanner was not found.")
    return row


def _policy_count(session: Session, tenant_id: str, provider_id: str) -> int:
    """How many knowledge bases scan with this scanner. A policy that is turned off does not count."""
    return (
        session.scalar(
            select(func.count())
            .select_from(FileScanPolicy)
            .where(
                FileScanPolicy.tenant_id == tenant_id,
                FileScanPolicy.provider_id == provider_id,
                FileScanPolicy.enabled.is_(True),
            )
        )
        or 0
    )


def _commit_unique_name(session: Session) -> None:
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise FileScanValidationError("A scanner with this name already exists.") from None
