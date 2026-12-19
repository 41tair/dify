from __future__ import annotations

from datetime import datetime
from io import BytesIO

import pytest
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import QueuePool

from extensions.ext_storage import storage
from extensions.storage.storage_type import StorageType
from models.enums import ApiTokenType, CreatorUserRole
from models.model import ApiToken, UploadFile
from repositories.knowledge_fs.query_image_file_repository import SQLAlchemyQueryImageFileRepository
from services.knowledge_fs import image_validation, service_query_image_upload
from services.knowledge_fs.errors import KnowledgeFSProductRequestRejectedError, KnowledgeFSQueryImageError
from services.knowledge_fs.image_contracts import IncomingImage
from services.knowledge_fs.query_image_service import QueryImageService
from services.knowledge_fs.service_api_contracts import KnowledgeFSServiceApiProfile
from services.knowledge_fs.service_query_image_upload import ServiceQueryImageUpload
from tests.helpers.unit.config_override import apply_config_overrides

TOKEN_ID = "00000000-0000-4000-8000-000000000001"
OTHER_TOKEN_ID = "00000000-0000-4000-8000-000000000002"
TENANT_ID = "00000000-0000-4000-8000-000000000003"
FILE_ID = "00000000-0000-4000-8000-000000000004"
PNG = b"\x89PNG\r\n\x1a\nimage"
PROFILE = KnowledgeFSServiceApiProfile(TENANT_ID, "control", TOKEN_ID, TOKEN_ID, "space", 1, 1, 1, 1, 1)
SUBJECT = f"dify-dataset-api-key:{TOKEN_ID}"


@pytest.fixture
def uploads(sqlite_session_factory: sessionmaker[Session]) -> ServiceQueryImageUpload:
    return ServiceQueryImageUpload(
        files=SQLAlchemyQueryImageFileRepository(session_maker=sqlite_session_factory),
        storage=storage,
        storage_type=lambda: StorageType.LOCAL.value,
    )


def _install(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    """Fake object storage only; database access runs against the shared SQLite fixture."""
    objects: dict[str, bytes] = {}
    monkeypatch.setattr(storage, "save", lambda key, body: objects.__setitem__(key, body))
    monkeypatch.setattr(storage, "delete", lambda key: objects.pop(key, None))
    monkeypatch.setattr(storage, "load", lambda key, **_kwargs: iter([objects[key]]))
    apply_config_overrides(monkeypatch, STORAGE_TYPE="local")
    return objects


def _seed_token(
    sqlite_session: Session,
    *,
    token_id: str = TOKEN_ID,
    tenant_id: str = TENANT_ID,
    token_type: ApiTokenType = ApiTokenType.DATASET,
) -> None:
    sqlite_session.add(ApiToken(id=token_id, tenant_id=tenant_id, type=token_type, token=f"token-{token_id}"))
    sqlite_session.commit()


def _file(body: bytes = PNG, *, mime_type: str = "image/png", filename: str = "image.png") -> IncomingImage:
    return IncomingImage(filename=filename, mimetype=mime_type, read=BytesIO(body).read)


def _record(*, role: CreatorUserRole = CreatorUserRole.DATASET_API_KEY, owner: str = TOKEN_ID) -> UploadFile:
    record = UploadFile(
        tenant_id=TENANT_ID,
        storage_type=StorageType.LOCAL,
        key="image-key",
        name="image.png",
        size=len(PNG),
        extension="png",
        mime_type="image/png",
        created_by_role=role,
        created_by=owner,
        created_at=datetime(2026, 7, 21, 12, 0),
        used=False,
    )
    record.id = FILE_ID
    return record


def test_upload_admission_and_inner_load_use_same_active_key_owner(
    uploads: ServiceQueryImageUpload,
    image_reader: QueryImageService,
    sqlite_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    objects = _install(monkeypatch)
    _seed_token(sqlite_session)

    response = uploads.upload(profile=PROFILE, file=_file())

    upload = sqlite_session.get(UploadFile, response["upload_file_id"])
    assert upload is not None
    assert upload.created_by_role is CreatorUserRole.DATASET_API_KEY
    assert upload.created_by == TOKEN_ID
    assert upload.tenant_id == TENANT_ID
    assert upload.key.startswith(f"upload_files/{TENANT_ID}/")
    assert response == {"upload_file_id": upload.id, "byte_size": len(PNG), "mime_type": "image/png"}
    assert objects[upload.key] == PNG

    service_query_image_upload.validate_service_query_image_references(
        uploads.files, profile=PROFILE, upload_file_ids=[upload.id]
    )

    sqlite_session.expire_all()
    marked = sqlite_session.get(UploadFile, upload.id)
    assert marked is not None
    assert marked.used_by == TOKEN_ID  # StringUUID receives the bare token id, never the subject prefix.
    assert marked.used

    result = image_reader.load(tenant_id=TENANT_ID, access_grant=None, subject_id=SUBJECT, upload_file_id=upload.id)
    assert result.body == PNG


@pytest.mark.parametrize(
    ("role", "owner", "actor", "tenant"),
    [
        (CreatorUserRole.DATASET_API_KEY, OTHER_TOKEN_ID, SUBJECT, TENANT_ID),
        (CreatorUserRole.ACCOUNT, TOKEN_ID, SUBJECT, TENANT_ID),
        (CreatorUserRole.END_USER, TOKEN_ID, SUBJECT, TENANT_ID),
        (CreatorUserRole.DATASET_API_KEY, TOKEN_ID, TOKEN_ID, TENANT_ID),
        (CreatorUserRole.DATASET_API_KEY, TOKEN_ID, SUBJECT, "foreign-tenant"),
    ],
)
def test_query_images_never_cross_creator_role_key_or_tenant(
    image_reader: QueryImageService,
    sqlite_session: Session,
    sqlite_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    role: CreatorUserRole,
    owner: str,
    actor: str,
    tenant: str,
) -> None:
    objects = _install(monkeypatch)
    _seed_token(sqlite_session)
    upload = _record(role=role, owner=owner)
    upload.tenant_id = tenant
    objects[upload.key] = PNG
    sqlite_session.add(upload)
    sqlite_session.commit()

    with pytest.raises(KnowledgeFSQueryImageError, match="not found"):
        SQLAlchemyQueryImageFileRepository(session_maker=sqlite_session_factory).check_references(
            tenant_id=TENANT_ID,
            account_id=actor,
            upload_file_ids=[FILE_ID],
            mark_used=True,
        )
    with pytest.raises(KnowledgeFSQueryImageError, match="not found"):
        image_reader.load(tenant_id=TENANT_ID, access_grant=None, subject_id=actor, upload_file_id=FILE_ID)

    sqlite_session.expire_all()
    persisted = sqlite_session.get(UploadFile, FILE_ID)
    assert persisted is not None
    assert not persisted.used


@pytest.mark.parametrize("subject", [SUBJECT, "dify-dataset-api-key:", "dify-dataset-api-key:invalid"])
def test_revoked_or_invalid_service_subject_cannot_read(
    image_reader: QueryImageService, monkeypatch: pytest.MonkeyPatch, subject: str
) -> None:
    _install(monkeypatch)
    # No ApiToken row: deleted credentials are revoked, so admission fails before any file lookup.

    with pytest.raises(KnowledgeFSQueryImageError, match="not found"):
        image_reader.load(tenant_id=TENANT_ID, access_grant=None, subject_id=subject, upload_file_id=FILE_ID)


@pytest.mark.parametrize(
    ("file", "status"),
    [
        (None, 400),
        (_file(b"", mime_type="image/png"), 422),
        (_file(PNG, mime_type="image/jpeg"), 422),
        (_file(b"<svg/>", mime_type="image/svg+xml"), 422),
        (_file(b"not-an-image", mime_type="image/png"), 422),
        (_file(filename="../image.png"), 422),
        (_file(b"x" * (image_validation.QUERY_IMAGE_MAX_BYTES + 1)), 413),
    ],
)
def test_upload_rejects_invalid_input_before_storage(
    uploads: ServiceQueryImageUpload,
    sqlite_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    file: IncomingImage | None,
    status: int,
) -> None:
    objects = _install(monkeypatch)
    _seed_token(sqlite_session)

    with pytest.raises(KnowledgeFSProductRequestRejectedError) as error:
        uploads.upload(profile=PROFILE, file=file)
    assert error.value.status_code == status
    assert not objects
    assert sqlite_session.scalar(select(UploadFile)) is None


@pytest.mark.parametrize("failure", ["commit", "storage", "revoke"])
def test_upload_failure_cleans_its_object(
    uploads: ServiceQueryImageUpload, sqlite_session: Session, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    objects = _install(monkeypatch)
    _seed_token(sqlite_session)

    if failure == "commit":

        def boom(_session: Session) -> None:
            raise RuntimeError("injected database failure")

        monkeypatch.setattr(Session, "commit", boom)

    def save(key: str, body: bytes) -> None:
        objects[key] = body
        if failure == "storage":
            raise RuntimeError("injected partial storage failure")
        if failure == "revoke":
            sqlite_session.execute(delete(ApiToken).where(ApiToken.id == TOKEN_ID))
            sqlite_session.commit()

    monkeypatch.setattr(storage, "save", save)
    with pytest.raises((RuntimeError, KnowledgeFSProductRequestRejectedError)):
        uploads.upload(profile=PROFILE, file=_file())
    assert not objects


def test_service_admission_reports_revoked_reference_as_safe_rejection(
    uploads: ServiceQueryImageUpload,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch)
    # No ApiToken row: the dataset credential was revoked.

    with pytest.raises(KnowledgeFSProductRequestRejectedError) as error:
        service_query_image_upload.validate_service_query_image_references(
            uploads.files, profile=PROFILE, upload_file_ids=[FILE_ID]
        )
    assert error.value.status_code == 422
    assert error.value.violations == [{"field": ["queryImages"], "type": "QUERY_IMAGE_NOT_FOUND"}]


def test_service_upload_releases_connection_before_stream_and_storage(
    uploads: ServiceQueryImageUpload,
    sqlite_session: Session,
    sqlite_engine: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_token(sqlite_session)
    calls: list[str] = []

    stream = BytesIO(PNG)

    def read(limit: int) -> bytes:
        assert isinstance(sqlite_engine.pool, QueuePool)
        assert sqlite_engine.pool.checkedout() == 0
        assert 0 < limit <= image_validation.QUERY_IMAGE_MAX_BYTES + 1 - stream.tell()
        calls.append("read")
        return stream.read(min(limit, 8))

    def save(_key: str, data: bytes) -> None:
        assert isinstance(sqlite_engine.pool, QueuePool)
        assert sqlite_engine.pool.checkedout() == 0
        assert data == PNG
        calls.append("save")

    monkeypatch.setattr(storage, "save", save)
    uploads.upload(profile=PROFILE, file=IncomingImage("input.png", "image/png", read))
    assert calls == ["read", "read", "read", "save"]


def test_short_reads_cannot_bypass_query_image_limit(
    uploads: ServiceQueryImageUpload, sqlite_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    objects = _install(monkeypatch)
    _seed_token(sqlite_session)
    monkeypatch.setattr(image_validation, "QUERY_IMAGE_MAX_BYTES", len(PNG))
    monkeypatch.setattr(service_query_image_upload, "QUERY_IMAGE_MAX_BYTES", len(PNG))
    stream = BytesIO(PNG + b"trailing bytes")

    def read(limit: int) -> bytes:
        return stream.read(min(limit, 8))

    with pytest.raises(KnowledgeFSProductRequestRejectedError) as error:
        uploads.upload(profile=PROFILE, file=IncomingImage("input.png", "image/png", read))
    assert error.value.status_code == 413
    assert stream.tell() == len(PNG) + 1
    assert not objects


def test_missing_key_rejects_upload_before_consuming_stream(uploads: ServiceQueryImageUpload) -> None:
    image = IncomingImage("input.png", "image/png", lambda _limit: pytest.fail("Should not read the upload"))
    with pytest.raises(KnowledgeFSProductRequestRejectedError) as caught:
        uploads.upload(profile=PROFILE, file=image)
    assert caught.value.status_code == 422
