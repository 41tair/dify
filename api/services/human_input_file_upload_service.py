from __future__ import annotations

import logging
import secrets
from datetime import timedelta
from typing import Protocol

from domain.human_input.enums import HumanInputFormKind, HumanInputFormStatus
from enums.creator import CreatorUserRole
from libs.datetime_utils import ensure_naive_utc, naive_utc_now
from machinery.context import AppRequestContext
from services.entities.remote_file import RemoteFileUploadResult
from services.entities.upload_file import FileUploadActor, UploadFileRecord
from services.human_input_v2.form_errors import FormStateError, HumanInputFormError, HumanInputFormErrorCode
from services.human_input_v2.upload_contracts import (
    HITL_UPLOAD_TOKEN_PREFIX,
    HumanInputFileUploadRepository,
    HumanInputUploadContext,
    HumanInputUploadFormRecord,
    HumanInputUploadToken,
    InvalidUploadTokenError,
    RemoteUploads,
    UploadFiles,
    UploadOwners,
)
from services.workflow.run_queries import RunReader

_TOKEN_RANDOM_BYTES = 32
logger = logging.getLogger(__name__)


class UploadForm(Protocol):
    @property
    def app_id(self) -> str: ...
    @property
    def tenant_id(self) -> str: ...
    @property
    def workflow_run_id(self) -> str | None: ...
    @property
    def form_kind(self) -> HumanInputFormKind: ...


def resolve_upload_owner(form: UploadForm, runs: RunReader, owners: UploadOwners) -> FileUploadActor:
    """Resolve an admitted form to its persisted initiator or test app creator, never the link visitor."""
    if form.workflow_run_id is not None:
        run = runs.run(AppRequestContext(tenant_id=form.tenant_id, app_id=form.app_id), form.workflow_run_id)
        if run is None or run.created_by_role not in {CreatorUserRole.ACCOUNT, CreatorUserRole.END_USER}:
            raise InvalidUploadTokenError()
        owner = owners.get_upload_owner(
            owner_id=run.created_by, owner_role=run.created_by_role, tenant_id=form.tenant_id, app_id=form.app_id
        )
    elif form.form_kind == HumanInputFormKind.DELIVERY_TEST:
        owner = owners.get_delivery_test_upload_owner(tenant_id=form.tenant_id, app_id=form.app_id)
    else:
        owner = None
    if owner is None:
        raise InvalidUploadTokenError()
    return owner


class HumanInputFileUploadService:
    """Coordinates HITL upload tokens, workflow-run owners, and form-file links.

    Standalone HITL uploads must be owned by the original workflow/chatflow
    initiator so that resume-time file restoration continues to flow through the
    normal file access checks. Delivery-test forms have no workflow run, so their
    uploads are scoped to the app creator account inside the form tenant.
    """

    _uploads: HumanInputFileUploadRepository
    _workflow_run_repository: RunReader
    _files: UploadFiles
    _remote_files: RemoteUploads

    def __init__(
        self,
        *,
        uploads: HumanInputFileUploadRepository,
        workflow_run_repository: RunReader,
        files: UploadFiles,
        remote_files: RemoteUploads,
        global_timeout_seconds: int,
    ) -> None:
        self._global_timeout_seconds = global_timeout_seconds
        self._uploads = uploads
        self._workflow_run_repository = workflow_run_repository
        self._files = files
        self._remote_files = remote_files

    def issue_upload_token(self, form_token: str) -> HumanInputUploadToken:
        """Create an upload token for an active human input recipient token."""

        form = self._uploads.get_form_by_recipient_token(form_token)
        if form is None:
            raise HumanInputFormError(HumanInputFormErrorCode.NOT_FOUND)

        self._ensure_form_active(form)
        upload_token = self._generate_unique_upload_token()
        self._uploads.create_upload_token(form=form, upload_token=upload_token)
        return HumanInputUploadToken(upload_token=upload_token, expires_at=form.expiration_time)

    def validate_upload_token(self, upload_token: str) -> HumanInputUploadContext:
        """Resolve an upload token and ensure the bound form is still active."""

        grant = self._uploads.get_upload_grant(upload_token)
        if grant is None:
            raise InvalidUploadTokenError()

        form = grant.form
        self._ensure_form_active(form)
        owner = resolve_upload_owner(form, self._workflow_run_repository, self._uploads)
        return HumanInputUploadContext(
            tenant_id=form.tenant_id,
            app_id=form.app_id,
            form_id=form.form_id,
            recipient_id=form.recipient_id,
            upload_token_id=grant.upload_token_id,
            owner=owner,
        )

    def record_upload_file(self, *, context: HumanInputUploadContext, file_id: str) -> None:
        """Record that a file was uploaded through a specific form upload token."""

        self._uploads.add_file(
            tenant_id=context.tenant_id,
            app_id=context.app_id,
            form_id=context.form_id,
            recipient_id=context.recipient_id,
            upload_token_id=context.upload_token_id,
            file_id=file_id,
            validate_form=self._ensure_form_active,
        )

    def upload_local_file(
        self,
        *,
        context: HumanInputUploadContext,
        filename: str,
        content: bytes,
        mimetype: str,
    ) -> UploadFileRecord:
        upload_file = self._files.upload_file(
            filename=filename,
            content=content,
            mimetype=mimetype,
            actor=context.owner,
            tenant_id=context.tenant_id,
        )
        try:
            self.record_upload_file(context=context, file_id=upload_file.id)
        except (InvalidUploadTokenError, FormStateError):
            self._reclaim_definite_publication_failure(context=context, file_id=upload_file.id)
            raise
        return upload_file

    def upload_remote_file(
        self,
        *,
        context: HumanInputUploadContext,
        url: str,
    ) -> RemoteFileUploadResult:
        upload_file = self._remote_files.upload_from_url(
            url=url,
            actor=context.owner,
            tenant_id=context.tenant_id,
        )
        try:
            self.record_upload_file(context=context, file_id=upload_file.id)
        except (InvalidUploadTokenError, FormStateError):
            self._reclaim_definite_publication_failure(context=context, file_id=upload_file.id)
            raise
        return upload_file

    def _reclaim_definite_publication_failure(self, *, context: HumanInputUploadContext, file_id: str) -> None:
        """Reclaim a created file only when link publication definitely did not commit.

        Repository owner/state errors are raised before the form-file link is
        staged. Generic database errors are intentionally not handled here:
        their commit result may be unknown, and the global liveness check must
        not race a link that could already be durable.
        """

        try:
            self._files.delete_file(tenant_id=context.tenant_id, file_id=file_id)
        except Exception:
            logger.exception("Failed to reclaim rejected HITL upload file %s", file_id)

    def _generate_unique_upload_token(self) -> str:
        return f"{HITL_UPLOAD_TOKEN_PREFIX}{secrets.token_urlsafe(_TOKEN_RANDOM_BYTES)}"

    def _ensure_form_active(self, form: HumanInputUploadFormRecord) -> None:
        if form.submitted_at is not None or form.status == HumanInputFormStatus.SUBMITTED:
            raise FormStateError(HumanInputFormErrorCode.ALREADY_SUBMITTED, form_id=form.form_id)
        if form.status in {HumanInputFormStatus.TIMEOUT, HumanInputFormStatus.EXPIRED}:
            raise FormStateError(HumanInputFormErrorCode.EXPIRED, form_id=form.form_id)

        now = naive_utc_now()
        if ensure_naive_utc(form.expiration_time) <= now:
            raise FormStateError(HumanInputFormErrorCode.EXPIRED, form_id=form.form_id)

        global_timeout_seconds = self._global_timeout_seconds
        if global_timeout_seconds <= 0 or form.workflow_run_id is None:
            return
        global_deadline = ensure_naive_utc(form.created_at) + timedelta(seconds=global_timeout_seconds)
        if global_deadline <= now:
            raise FormStateError(HumanInputFormErrorCode.EXPIRED, form_id=form.form_id)
