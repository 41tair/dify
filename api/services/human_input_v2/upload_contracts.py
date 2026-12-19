"""Detached recipient capabilities and file ownership contracts shared by v1 and v2 forms."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from domain.human_input.enums import HumanInputFormKind, HumanInputFormStatus
from domain.human_input_v2.form import Form
from enums.creator import CreatorUserRole
from services.entities.remote_file import RemoteFileUploadResult
from services.entities.upload_file import FileUploadActor, UploadFileRecord

HITL_UPLOAD_TOKEN_PREFIX = "hitl_upload_"
V2_UPLOAD_TOKEN_PREFIX = "hitl_v2_upload_"


@dataclass(frozen=True)
class HumanInputUploadToken:
    upload_token: str
    expires_at: datetime


@dataclass(frozen=True)
class HumanInputUploadFormRecord:
    form_id: str
    recipient_id: str
    tenant_id: str
    app_id: str
    workflow_run_id: str | None
    form_kind: HumanInputFormKind
    status: HumanInputFormStatus
    submitted_at: datetime | None
    expiration_time: datetime
    created_at: datetime


@dataclass(frozen=True)
class HumanInputUploadGrantRecord:
    upload_token_id: str
    form: HumanInputUploadFormRecord


@dataclass(frozen=True)
class HumanInputUploadContext:
    tenant_id: str
    app_id: str
    form_id: str
    recipient_id: str
    upload_token_id: str
    owner: FileUploadActor


class InvalidUploadTokenError(Exception):
    pass


class UploadOwners(Protocol):
    def get_upload_owner(
        self,
        *,
        owner_id: str,
        owner_role: CreatorUserRole,
        tenant_id: str,
        app_id: str,
    ) -> FileUploadActor | None: ...

    def get_delivery_test_upload_owner(self, *, tenant_id: str, app_id: str) -> FileUploadActor | None: ...


class HumanInputFileUploadRepository(UploadOwners, Protocol):
    def get_form_by_recipient_token(self, form_token: str) -> HumanInputUploadFormRecord | None: ...

    def create_upload_token(self, *, form: HumanInputUploadFormRecord, upload_token: str) -> None: ...

    def get_upload_grant(self, upload_token: str) -> HumanInputUploadGrantRecord | None: ...

    def add_file(
        self,
        *,
        tenant_id: str,
        app_id: str,
        form_id: str,
        recipient_id: str,
        upload_token_id: str,
        file_id: str,
        validate_form: Callable[[HumanInputUploadFormRecord], None],
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class HumanInputV2UploadContext:
    form: Form
    owner: FileUploadActor


class PublicUploadForms(Protocol):
    def authorize_public_form(self, *, form_token: str) -> Form: ...


class FormFileWriter(Protocol):
    """Only the creator-scoped write used by a form, with no custom storage limits."""

    def upload_file(
        self, *, actor: FileUploadActor, tenant_id: str, filename: str, content: bytes, mimetype: str
    ) -> UploadFileRecord: ...


class UploadFiles(FormFileWriter, Protocol):
    def delete_file(self, *, tenant_id: str, file_id: str) -> None: ...


class RemoteUploads(Protocol):
    def upload_from_url(self, *, url: str, actor: FileUploadActor, tenant_id: str) -> RemoteFileUploadResult: ...
