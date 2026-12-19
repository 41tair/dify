"""Channel discovery for admitted workspace administrators and authenticated members."""

from collections.abc import Callable
from dataclasses import dataclass

from domain.human_input_v2.email_channel import EmailChannelView
from domain.human_input_v2.entities import DebugChannel, EmailProviderType, IMProvider
from domain.human_input_v2.values import AccountId, DirectoryScope, TenantId, WorkspaceScope, directory_scope
from services.human_input_v2.email_channel_management_service import HumanInputEmailChannelManagementService
from services.human_input_v2.im_channel_contracts import IMChannelView
from services.human_input_v2.im_channel_service import IMChannelService


@dataclass(slots=True)
class WorkspaceChannels:
    """Select the configured channel owners without using credentials for discovery."""

    email: HumanInputEmailChannelManagementService
    im: Callable[[TenantId, AccountId], IMChannelService]
    tenant_email: Callable[[], bool]
    centrally_managed: Callable[[], bool]
    global_mail_ready: Callable[[], bool]
    test_availability: Callable[[DirectoryScope, bool], tuple[IMProvider | None, bool]]

    def available_providers(
        self,
        tenant_id: TenantId,
        account_id: AccountId,
    ) -> tuple[tuple[EmailProviderType, ...], tuple[IMProvider, ...]]:
        """List supported providers for an admitted administrator without accessing disabled owners."""
        email = self.email.available_providers() if self.tenant_email() else ()
        return email, self.im(tenant_id, account_id).available_providers()

    def configured(
        self,
        tenant_id: TenantId,
        account_id: AccountId,
    ) -> tuple[EmailChannelView | None, IMChannelView | None]:
        """Return credential-free views for this workspace without decryption or provider I/O."""
        email = self.email.get_current(WorkspaceScope(tenant_id)) if self.tenant_email() else None
        return email, self.im(tenant_id, account_id).get_current()

    def test_channels(self, tenant_id: TenantId) -> tuple[DebugChannel, ...]:
        """List test destinations for any authenticated member without granting management rights.

        Enterprise reads deployment IM and global mail. Other deployments use workspace IM
        and only Cloud reads tenant email. Read failures propagate before any delivery.
        """
        central = self.centrally_managed()
        scope = directory_scope(tenant_id, centrally_managed=central)
        im, email = self.test_availability(scope, not central and self.tenant_email())
        channels: list[DebugChannel] = []
        email_available = self.global_mail_ready() if central else email
        if email_available:
            channels.append(DebugChannel.EMAIL)
        if im is not None:
            channels.append(DebugChannel(im.value))
        return tuple(channels)
