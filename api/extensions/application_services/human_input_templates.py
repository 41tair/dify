"""Workspace-scoped dependencies for one editor's message-template test."""

from sqlalchemy.orm import Session, sessionmaker

from adapters.human_input_v2.im_provider.factory import build_im_provider_adapter
from adapters.human_input_v2.im_tenant_credential_cipher import TenantBoundCredentialCipher
from adapters.human_input_v2.resend_channel import ResendProviderGateway
from domain.human_input_v2.im_protocols import IMProviderAdapter
from domain.human_input_v2.values import AccountId, TenantId
from extensions.ext_key_provider import key_provider_manager
from graphon.variable_loader import VariableLoader
from machinery.context import RequestContext
from repositories.human_input_v2.email_channel.repository import SQLAlchemyEmailChannelRepository
from services.account_ports import AccountSnapshotQuery
from services.human_input_v2.form_service import HumanInputDeliveryTestFormService
from services.human_input_v2.im_channel_contracts import IMChannel
from services.human_input_v2.im_credential_codec import IMCredentialCodec
from services.human_input_v2.message_template_test_service import MessageTemplateTestError, MessageTemplateTestService
from services.workflow_draft_variable_service import DraftVarLoader


def build_message_template_test_service(
    sessions: sessionmaker[Session], accounts: AccountSnapshotQuery, context: RequestContext
) -> MessageTemplateTestService:
    """Resolve the authenticated sender in a short read and bind all rendering to the admitted workspace."""
    tenant_id = context.active_workspace_id
    account_id = context.account_id
    account = accounts.get(account_id)
    if account is None:
        raise MessageTemplateTestError("The current editor is no longer available.")

    def build_adapter(channel: IMChannel) -> IMProviderAdapter:
        cipher = TenantBoundCredentialCipher(key_provider_manager.provider, tenant_id)
        credentials = IMCredentialCodec(cipher).load(channel.provider, channel.encrypted_credentials)
        return build_im_provider_adapter(credentials)

    def build_variable_loader(app_id: str) -> VariableLoader:
        with sessions() as session:
            return DraftVarLoader(
                engine=session.get_bind().engine, app_id=app_id, tenant_id=tenant_id, user_id=account_id
            )

    return MessageTemplateTestService(
        session_factory=sessions,
        tenant_id=TenantId(tenant_id),
        account_id=AccountId(account_id),
        account_email=account.email,
        email_repository_factory=SQLAlchemyEmailChannelRepository,
        email_gateway=ResendProviderGateway(),
        im_adapter_factory=build_adapter,
        form_service=HumanInputDeliveryTestFormService(
            session_factory=sessions,
            tenant_id=TenantId(tenant_id),
            account_id=AccountId(account_id),
            variable_loader_factory=build_variable_loader,
        ),
    )
