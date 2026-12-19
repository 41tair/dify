"""Application composition for Human Input workspace channel management."""

from sqlalchemy.orm import Session, sessionmaker

from adapters.human_input_v2.email_credential_codec import load_email_credentials, seal_email_credentials
from adapters.human_input_v2.im_provider.factory import check_credentials
from adapters.human_input_v2.im_tenant_credential_cipher import TenantBoundCredentialCipher
from adapters.human_input_v2.resend_channel import ResendProviderGateway
from configs import dify_config
from configs.deploy import IMEventTransportMode
from domain.human_input_v2.values import AccountId, TenantId
from extensions.ext_key_provider import key_provider_manager
from extensions.ext_mail import mail
from repositories.human_input_v2.channel_discovery import SQLAlchemyChannelDiscovery
from repositories.human_input_v2.email_channel.repository import SQLAlchemyEmailChannelStore
from repositories.human_input_v2.sqlalchemy_im_channel_repository import WorkspaceIMChannelStore
from services.feature_service import FeatureService
from services.human_input_v2.email_channel_management_service import HumanInputEmailChannelManagementService
from services.human_input_v2.im_channel_service import IMChannelService, im_provider_webhook_url
from services.human_input_v2.im_contact_sync.composition import resolve_channel
from services.human_input_v2.im_credential_codec import IMCredentialCodec
from services.human_input_v2.workspace_channels import WorkspaceChannels


def build_human_input_channels(sessions: sessionmaker[Session]) -> WorkspaceChannels:
    """Bind channel ports to the app database and resolve IM keys only for the admitted workspace."""

    def im(tenant_id: TenantId, account_id: AccountId) -> IMChannelService:
        """Use a single tenant for storage and encryption, and the authenticated actor for write attribution."""
        cipher = TenantBoundCredentialCipher(key_provider_manager.provider, str(tenant_id))
        return IMChannelService(
            WorkspaceIMChannelStore(sessions, tenant_id, account_id),
            IMCredentialCodec(cipher),
            check_credentials,
            (lambda webhook_id: im_provider_webhook_url(dify_config.TRIGGER_URL, webhook_id))
            if dify_config.HUMAN_INPUT_IM_EVENT_TRANSPORT_MODE is IMEventTransportMode.WEBHOOK
            else None,
        )

    return WorkspaceChannels(
        email=HumanInputEmailChannelManagementService(
            ResendProviderGateway(),
            repository=SQLAlchemyEmailChannelStore(sessions),
            seal=seal_email_credentials,
            load=load_email_credentials,
        ),
        im=im,
        tenant_email=FeatureService.use_tenant_scoped_email_config,
        centrally_managed=FeatureService.is_im_centrally_managed,
        global_mail_ready=lambda: mail.is_inited(),
        test_availability=SQLAlchemyChannelDiscovery(sessions, resolve_channel).availability,
    )
