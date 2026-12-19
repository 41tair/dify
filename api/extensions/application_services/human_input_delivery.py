"""Bind credentials and provider I/O outside delivery transactions."""

from __future__ import annotations

import logging
from collections.abc import Callable

from kombu.exceptions import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from adapters.human_input_v2.im_provider import factory as im_adapter_factory_module
from adapters.human_input_v2.im_tenant_credential_cipher import TenantBoundCredentialCipher
from configs import dify_config
from core.helper import encrypter
from domain.human_input_v2.form import Form
from domain.human_input_v2.im_protocols import IMProviderAdapter
from domain.human_input_v2.values import TenantId
from extensions.ext_key_provider import key_provider_manager
from factories.human_input_v2_form_presentation import render_filled_content
from graphon.file import helpers as file_helpers
from repositories.human_input_v2.deliveries import SQLAlchemyDeliveryTransactions
from repositories.human_input_v2.sqlalchemy_file_upload_repository import SQLAlchemyFileUploadRepository
from repositories.workflow.human_input.file_upload_repository import SQLAlchemyHumanInputFileUploadRepository
from services.feature_service import FeatureService
from services.human_input_file_upload_service import HumanInputFileUploadService
from services.human_input_v2.delivery_service import HumanInputDeliveryService, build_form_request_url
from services.human_input_v2.email_channel_contracts import (
    EmailClient,
)
from services.human_input_v2.file_upload_service import HumanInputV2FileUploadService
from services.human_input_v2.im_card_service import HumanInputIMCardService
from services.human_input_v2.im_channel_contracts import IMChannel
from services.human_input_v2.im_credential_codec import IMCredentialCodec, IMCredentialError
from services.human_input_v2.upload_contracts import PublicUploadForms, RemoteUploads, UploadFiles
from services.workflow.run_queries import RunReader

logger = logging.getLogger(__name__)


def _workspace_adapter(tenant_id: TenantId, channel: IMChannel) -> IMProviderAdapter:
    if FeatureService.is_im_centrally_managed():
        # Deployment envelopes require a deployment-owned adapter, never a workspace key.
        raise IMCredentialError("The deployment's credential-bound adapter factory is required")
    cipher = TenantBoundCredentialCipher(key_provider_manager.provider, str(tenant_id))
    credentials = IMCredentialCodec(cipher).load(channel.provider, channel.encrypted_credentials)
    return im_adapter_factory_module.build_im_provider_adapter(credentials)


def compose_delivery_service(
    *,
    session_factory: Callable[[], Session],
    email_client: EmailClient | None,
    im_adapter_factory: Callable[[IMChannel], IMProviderAdapter] | None = None,
) -> HumanInputDeliveryService:
    def adapter(tenant_id: TenantId, channel: IMChannel) -> IMProviderAdapter:
        if im_adapter_factory is not None:
            return im_adapter_factory(channel)
        return _workspace_adapter(tenant_id, channel)

    return HumanInputDeliveryService(
        transactions=SQLAlchemyDeliveryTransactions(session_factory, FeatureService.is_im_centrally_managed),
        email_client=email_client,
        adapter=adapter,
        encrypt_token=encrypter.encrypt_token,
        request_url=lambda token, auth_type: build_form_request_url(
            token, auth_type, console_web_url=dify_config.CONSOLE_WEB_URL, app_web_url=dify_config.APP_WEB_URL
        ),
    )


def _publish_card_update(form: Form, delivery_id: str) -> None:
    from tasks.human_input_im_card_tasks import update_human_input_im_card_task

    try:
        update_human_input_im_card_task.apply_async(
            kwargs={"tenant_id": str(form.tenant_id), "form_id": form.id, "delivery_id": delivery_id}
        )
    except OperationalError:
        # A single broker failure must not suppress updates for other recipients.
        logger.exception(
            "Failed to enqueue Human Input IM card update tenant_id=%s form_id=%s delivery_id=%s",
            form.tenant_id,
            form.id,
            delivery_id,
        )


def _render_submission(form: Form) -> str:
    assert form.submission is not None, "A submitted form must retain its accepted submission"
    return render_filled_content(form.resolved_form, form.submission.normalized_submission_data)


def build_card_service(*, session_factory: Callable[[], Session]) -> HumanInputIMCardService:
    return HumanInputIMCardService(
        reads=SQLAlchemyDeliveryTransactions(session_factory, FeatureService.is_im_centrally_managed),
        adapter=_workspace_adapter,
        publish=_publish_card_update,
        render=_render_submission,
    )


def build_form_uploads(
    *,
    sessions: sessionmaker[Session],
    forms: PublicUploadForms,
    runs: RunReader,
    files: UploadFiles,
    remote_files: RemoteUploads,
) -> tuple[HumanInputFileUploadService, HumanInputV2FileUploadService]:
    """Share the admitted run reader and storage capabilities across both grant formats."""
    return (
        HumanInputFileUploadService(
            uploads=SQLAlchemyHumanInputFileUploadRepository(session_factory=sessions),
            workflow_run_repository=runs,
            files=files,
            remote_files=remote_files,
            global_timeout_seconds=dify_config.HUMAN_INPUT_GLOBAL_TIMEOUT_SECONDS,
        ),
        HumanInputV2FileUploadService(
            forms=forms,
            owners=SQLAlchemyFileUploadRepository(sessions, require_tenant=False),
            runs=runs,
            files=files,
            remote_files=remote_files,
            sign_file=lambda upload_file_id: file_helpers.get_signed_file_url(upload_file_id=upload_file_id),
            secret_key=lambda: dify_config.SECRET_KEY,
        ),
    )
