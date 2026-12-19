"""SQLAlchemy persistence adapter for human-input file uploads."""

from collections.abc import Callable
from typing import override

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from domain.human_input.recipients import allows_public_link
from models.human_input import (
    HumanInputForm,
    HumanInputFormRecipient,
    HumanInputFormUploadFile,
    HumanInputFormUploadToken,
)
from models.model import App
from repositories.file.upload_file_repository import (
    lock_and_validate_owned_upload_files_in_session,
)
from repositories.human_input_v2.sqlalchemy_file_upload_repository import SQLAlchemyFileUploadRepository
from services.human_input_v2.upload_contracts import (
    HumanInputFileUploadRepository,
    HumanInputUploadFormRecord,
    HumanInputUploadGrantRecord,
    InvalidUploadTokenError,
)


class SQLAlchemyHumanInputFileUploadRepository(SQLAlchemyFileUploadRepository, HumanInputFileUploadRepository):
    def __init__(self, *, session_factory: sessionmaker[Session]) -> None:
        super().__init__(session_factory, require_tenant=True)

    @override
    def get_form_by_recipient_token(self, form_token: str) -> HumanInputUploadFormRecord | None:
        stmt = (
            select(HumanInputFormRecipient, HumanInputForm)
            .join(HumanInputForm, HumanInputForm.id == HumanInputFormRecipient.form_id)
            .where(HumanInputFormRecipient.access_token == form_token)
            .limit(1)
        )
        with self._session_factory() as session:
            row = session.execute(stmt).one_or_none()
            if row is None:
                return None
            recipient, form = row
            if not allows_public_link(recipient.recipient_type):
                return None
            return self._to_form_record(form=form, recipient_id=recipient.id)

    @override
    def create_upload_token(self, *, form: HumanInputUploadFormRecord, upload_token: str) -> None:
        with self._session_factory.begin() as session:
            session.add(
                HumanInputFormUploadToken(
                    tenant_id=form.tenant_id,
                    app_id=form.app_id,
                    form_id=form.form_id,
                    recipient_id=form.recipient_id,
                    token=upload_token,
                )
            )

    @override
    def get_upload_grant(self, upload_token: str) -> HumanInputUploadGrantRecord | None:
        stmt = (
            select(HumanInputFormUploadToken, HumanInputForm, HumanInputFormRecipient.recipient_type)
            .join(HumanInputForm, HumanInputForm.id == HumanInputFormUploadToken.form_id)
            .join(HumanInputFormRecipient, HumanInputFormRecipient.id == HumanInputFormUploadToken.recipient_id)
            .where(
                HumanInputFormUploadToken.token == upload_token,
                HumanInputFormUploadToken.tenant_id == HumanInputForm.tenant_id,
                HumanInputFormUploadToken.app_id == HumanInputForm.app_id,
                HumanInputFormRecipient.form_id == HumanInputForm.id,
            )
            .limit(1)
        )
        with self._session_factory() as session:
            row = session.execute(stmt).one_or_none()
            if row is None:
                return None
            token, form, recipient_type = row
            if not allows_public_link(recipient_type):
                return None
            return HumanInputUploadGrantRecord(
                upload_token_id=token.id,
                form=self._to_form_record(form=form, recipient_id=token.recipient_id),
            )

    @override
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
    ) -> None:
        with self._session_factory.begin() as session:
            # Every HITL writer and conversation cleanup uses the same stable
            # form -> recipient -> token order. The UploadFile lock follows the
            # owner chain so cleanup cannot delete the form and then miss a
            # late link inserted from a pre-upload snapshot.
            current_form = self._lock_and_validate_upload_owner(
                session,
                tenant_id=tenant_id,
                app_id=app_id,
                form_id=form_id,
                recipient_id=recipient_id,
                upload_token_id=upload_token_id,
            )
            validate_form(current_form)
            lock_and_validate_owned_upload_files_in_session(
                session,
                tenant_id=tenant_id,
                upload_file_ids=(file_id,),
            )
            session.add(
                HumanInputFormUploadFile(
                    tenant_id=tenant_id,
                    app_id=app_id,
                    form_id=form_id,
                    upload_file_id=file_id,
                    upload_token_id=upload_token_id,
                )
            )

    @staticmethod
    def _lock_and_validate_upload_owner(
        session: Session,
        *,
        tenant_id: str,
        app_id: str,
        form_id: str,
        recipient_id: str,
        upload_token_id: str,
    ) -> HumanInputUploadFormRecord:
        app_exists = session.scalar(
            select(App.id)
            .where(
                App.id == app_id,
                App.tenant_id == tenant_id,
            )
            .with_for_update(read=True)
        )
        if app_exists is None:
            raise InvalidUploadTokenError()

        # The form is the aggregate owner. Conversation cleanup takes these
        # same locks in form -> recipient -> token order before removing links.
        form = session.scalar(
            select(HumanInputForm)
            .where(
                HumanInputForm.id == form_id,
                HumanInputForm.tenant_id == tenant_id,
                HumanInputForm.app_id == app_id,
            )
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        if form is None:
            raise InvalidUploadTokenError()

        recipient = session.scalar(
            select(HumanInputFormRecipient)
            .where(
                HumanInputFormRecipient.id == recipient_id,
                HumanInputFormRecipient.form_id == form_id,
            )
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        if recipient is None or not allows_public_link(recipient.recipient_type):
            raise InvalidUploadTokenError()

        upload_token = session.scalar(
            select(HumanInputFormUploadToken)
            .where(
                HumanInputFormUploadToken.id == upload_token_id,
                HumanInputFormUploadToken.tenant_id == tenant_id,
                HumanInputFormUploadToken.app_id == app_id,
                HumanInputFormUploadToken.form_id == form_id,
                HumanInputFormUploadToken.recipient_id == recipient_id,
            )
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
        if upload_token is None:
            raise InvalidUploadTokenError()
        return SQLAlchemyHumanInputFileUploadRepository._to_form_record(form=form, recipient_id=recipient.id)

    @staticmethod
    def _to_form_record(*, form: HumanInputForm, recipient_id: str) -> HumanInputUploadFormRecord:
        return HumanInputUploadFormRecord(
            form_id=form.id,
            recipient_id=recipient_id,
            tenant_id=form.tenant_id,
            app_id=form.app_id,
            workflow_run_id=form.workflow_run_id,
            form_kind=form.form_kind,
            status=form.status,
            submitted_at=form.submitted_at,
            expiration_time=form.expiration_time,
            created_at=form.created_at,
        )
