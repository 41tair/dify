import io
from pathlib import Path
from typing import override
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from pytest_mock import MockerFixture
from sqlalchemy.orm import Session, sessionmaker

from adapters.files.signature import get_signed_file_uri_for_plugin, verify_plugin_file_signature
from adapters.files.tool_file_manager import ToolFileManager
from extensions.ext_storage import Storage
from extensions.storage.opendal_storage import OpenDALStorage
from models.account import TenantAccountJoin, TenantAccountRole
from models.tools import ToolFile
from repositories.file.plugin_file_upload_repository import SQLAlchemyPluginFileUploadOwnerRepository
from runtime_contracts.file_reference import build_file_reference
from services.entities.file_delivery import PluginFileUploadResult, PluginUploadUserFrom
from services.errors.file import FileTooLargeError, PluginFileUploadAccessDeniedError
from services.plugin_file_upload_gateway import ToolFilePluginUploadGateway
from services.plugin_file_upload_service import PluginFileUploadService
from tests.helpers.unit.model_factories import make_account, make_end_user, make_tenant


@pytest.fixture
def owners(sqlite_session_factory: sessionmaker[Session]) -> SQLAlchemyPluginFileUploadOwnerRepository:
    with sqlite_session_factory.begin() as session:
        session.add_all(
            [
                make_tenant(tenant_id="tenant-id"),
                make_account(account_id="user-id"),
                make_end_user(end_user_id="user-id", tenant_id="tenant-id"),
                TenantAccountJoin(tenant_id="tenant-id", account_id="user-id", role=TenantAccountRole.NORMAL),
            ]
        )
    return SQLAlchemyPluginFileUploadOwnerRepository(session_factory=sqlite_session_factory)


@pytest.fixture(autouse=True)
def storage(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Storage:
    storage = Storage()
    storage.storage_runner = OpenDALStorage(scheme="fs", root=str(tmp_path))
    monkeypatch.setattr("adapters.files.tool_file_manager.storage", storage)
    return storage


@pytest.fixture
def files(mocker: MockerFixture) -> ToolFilePluginUploadGateway:
    mocker.patch("services.plugin_file_upload_gateway.sign_tool_file", return_value="signed-url")
    tool_files = ToolFileManager()
    return ToolFilePluginUploadGateway(tool_files=tool_files)


@pytest.fixture
def service(
    owners: SQLAlchemyPluginFileUploadOwnerRepository, files: ToolFilePluginUploadGateway
) -> PluginFileUploadService:
    return PluginFileUploadService(owners=owners, files=files, verify=verify_plugin_file_signature)


def _upload(
    service: PluginFileUploadService,
    *,
    stream: io.BytesIO | Mock | None = None,
    user_id: str = "user-id",
    user_from: PluginUploadUserFrom = None,
    max_size: int | None = None,
    invalid_signature: bool = False,
) -> PluginFileUploadResult:
    uri = get_signed_file_uri_for_plugin(
        filename="report.pdf",
        mimetype="application/pdf",
        tenant_id="tenant-id",
        user_id=user_id,
        user_from=user_from,
        conversation_id="conversation-id",
        max_size=max_size,
    )
    query = parse_qs(urlsplit(uri).query)
    return service.upload(
        stream=stream or io.BytesIO(b"data"),
        filename="report.pdf",
        mimetype="application/pdf",
        tenant_id="tenant-id",
        user_id=user_id,
        user_from=user_from,
        conversation_id="conversation-id",
        timestamp=query["timestamp"][0],
        nonce=query["nonce"][0],
        sign="bad" if invalid_signature else query["sign"][0],
        max_size=max_size,
    )


@pytest.mark.parametrize("user_from", [None, "end-user", "account"])
def test_valid_ticket_authorizes_owner_then_stores_file(
    service: PluginFileUploadService,
    owners: SQLAlchemyPluginFileUploadOwnerRepository,
    files: ToolFilePluginUploadGateway,
    user_from: PluginUploadUserFrom,
    storage: Storage,
    sqlite_session: Session,
    mocker: MockerFixture,
) -> None:
    store = mocker.spy(files, "store")
    owner_exists = mocker.spy(owners, "owner_exists")
    stream = io.BytesIO(b"data")

    result = _upload(service, stream=stream, user_from=user_from)

    persisted = sqlite_session.get(ToolFile, result.id)
    assert persisted is not None
    assert result == PluginFileUploadResult(
        id=persisted.id,
        reference=build_file_reference(record_id=persisted.id),
        name="report.pdf",
        size=4,
        extension=".pdf",
        mime_type="application/pdf",
        preview_url="signed-url",
        source_url=None,
        original_url=None,
        user_id="user-id",
        tenant_id="tenant-id",
        conversation_id="conversation-id",
        file_key=persisted.file_key,
    )
    assert storage.load_once(persisted.file_key) == b"data"
    owner_exists.assert_called_once_with(
        tenant_id="tenant-id",
        user_id="user-id",
        user_from=user_from,
    )
    store.assert_called_once_with(
        user_id="user-id",
        tenant_id="tenant-id",
        conversation_id="conversation-id",
        content=b"data",
        mimetype="application/pdf",
        filename="report.pdf",
    )


def test_invalid_signature_has_no_database_or_stream_side_effect(
    service: PluginFileUploadService,
    owners: SQLAlchemyPluginFileUploadOwnerRepository,
    files: ToolFilePluginUploadGateway,
    mocker: MockerFixture,
) -> None:
    store = mocker.spy(files, "store")
    owner_exists = mocker.spy(owners, "owner_exists")
    stream = Mock()

    with pytest.raises(PluginFileUploadAccessDeniedError):
        _upload(service, stream=stream, invalid_signature=True)

    owner_exists.assert_not_called()
    stream.read.assert_not_called()
    store.assert_not_called()


def test_unknown_owner_is_rejected_before_reading_or_storing(
    service: PluginFileUploadService,
    files: ToolFilePluginUploadGateway,
    mocker: MockerFixture,
) -> None:
    store = mocker.spy(files, "store")
    stream = Mock()

    with pytest.raises(PluginFileUploadAccessDeniedError):
        _upload(service, stream=stream, user_id="unknown-user", user_from="account")

    stream.read.assert_not_called()
    store.assert_not_called()


def test_signed_size_reads_only_one_byte_beyond_the_limit(
    service: PluginFileUploadService,
    files: ToolFilePluginUploadGateway,
    mocker: MockerFixture,
) -> None:
    store = mocker.spy(files, "store")

    class FragmentedStream(io.BytesIO):
        @override
        def read(self, size: int | None = -1, /) -> bytes:
            return super().read(2 if size is None or size < 0 else min(size, 2))

    stream = FragmentedStream(b"data")
    _upload(service, stream=stream, max_size=4)
    assert stream.tell() == 4
    excess = FragmentedStream(b"12345678")
    with pytest.raises(FileTooLargeError):
        _upload(service, stream=excess, max_size=4)
    assert excess.tell() == 5
    store.assert_called_once()
    assert store.call_args.kwargs["content"] == b"data"


def test_zero_signed_size_accepts_an_empty_file(
    service: PluginFileUploadService,
    files: ToolFilePluginUploadGateway,
    mocker: MockerFixture,
) -> None:
    store = mocker.spy(files, "store")
    stream = Mock()
    stream.read.return_value = b""

    _upload(service, stream=stream, max_size=0)

    stream.read.assert_called_once_with(1)
    assert store.call_args.kwargs["content"] == b""


@pytest.mark.parametrize(
    ("max_size", "content"),
    [
        pytest.param(4, b"12345", id="positive-limit"),
        pytest.param(0, b"1", id="zero-limit"),
    ],
)
def test_signed_size_rejects_oversized_content_before_storage(
    service: PluginFileUploadService,
    files: ToolFilePluginUploadGateway,
    max_size: int,
    content: bytes,
    mocker: MockerFixture,
) -> None:
    store = mocker.spy(files, "store")
    stream = Mock()
    stream.read.return_value = content

    with pytest.raises(FileTooLargeError, match="signed upload limit"):
        _upload(service, stream=stream, max_size=max_size)

    stream.read.assert_called_once_with(max_size + 1)
    store.assert_not_called()
