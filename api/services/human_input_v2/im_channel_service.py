"""Owner-bound application service for Human Input IM Channel management."""

from __future__ import annotations

import secrets
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import quote

from pydantic import NaiveDatetime
from yarl import URL

from domain.human_input_v2.channel_credentials import ChannelEncryptedCredentials
from domain.human_input_v2.credential_test import (
    CredentialTestFailure,
    CredentialTestRejectedError,
    CredentialTestSuccess,
)
from domain.human_input_v2.entities import IMProvider
from domain.human_input_v2.im_credentials import (
    DingTalkCredentials,
    FeishuCredentials,
    IMProviderCredentials,
    LarkCredentials,
    MSTeamsCredentials,
    SlackCredentials,
    WeComCredentials,
)
from domain.human_input_v2.values import IMChannelId
from libs.datetime_utils import naive_utc_now
from libs.uuid_utils import uuidv7
from services.human_input_v2.credential_update import (
    IMCredentialsUpdate,
    merge_im_credentials,
)
from services.human_input_v2.errors import (
    ChannelAlreadyConfiguredError,
    ChannelNotFoundError,
    ProviderConfigurationUpdatedError,
    ReplacementRequiredError,
)
from services.human_input_v2.im_channel_contracts import (
    IMChannel,
    IMChannelAlreadyConfiguredError,
    IMChannelDetailView,
    IMChannelStatus,
    IMChannelStore,
    IMChannelView,
    StaleIMChannelWriteError,
    WebhookId,
)
from services.human_input_v2.im_credential_codec import IMCredentialCodec

_AVAILABLE_PROVIDERS = (
    IMProvider.SLACK,
    IMProvider.FEISHU,
    IMProvider.LARK,
    IMProvider.DING_TALK,
    IMProvider.MS_TEAMS,
    IMProvider.WE_COM,
)
_INITIAL_CONFIG_VERSION = 1
_IM_CALLBACK_PATH = "/callbacks/human-input/v2/im"


def im_provider_webhook_url(trigger_url: str, webhook_id: WebhookId) -> str:
    """Build a Human Input callback URL from the current public Trigger base URL."""

    base_url = URL(trigger_url)
    escaped_webhook_id = quote(str(webhook_id), safe="")
    callback_path = f"{base_url.raw_path.rstrip('/')}{_IM_CALLBACK_PATH}/{escaped_webhook_id}"
    return str(base_url.with_path(callback_path, encoded=True).with_query(None).with_fragment(None))


@dataclass(frozen=True, slots=True)
class _PreparedIMChannelConfiguration:
    """Private provider result used only while constructing a complete Channel.

    This is deliberately not a Domain contract: it combines provider I/O and
    credential-protection results that exist only inside this application use case.
    """

    provider: IMProvider
    provider_tenant_id: str
    encrypted_credentials: ChannelEncryptedCredentials
    app_identifier: str

    def __post_init__(self) -> None:
        provider_tenant_id = self.provider_tenant_id.strip()
        if not provider_tenant_id:
            raise ValueError("provider tenant id must not be blank")
        object.__setattr__(self, "provider_tenant_id", provider_tenant_id)


class IMChannelService:
    """Shared IM Channel management implementation bound to one owner."""

    def __init__(
        self,
        store: IMChannelStore,
        credential_codec: IMCredentialCodec,
        check_credentials: Callable[[IMProviderCredentials], CredentialTestSuccess | CredentialTestFailure],
        webhook_url: Callable[[WebhookId], str] | None,
    ) -> None:
        """Bind persistence and credential checks to one owner. Stream mode supplies no webhook builder."""
        self._store = store
        self._credential_codec = credential_codec
        self._check_credentials = check_credentials
        self._webhook_url = webhook_url

    def available_providers(self) -> tuple[IMProvider, ...]:
        """Return provider discriminators accepted by complete credentials."""

        return _AVAILABLE_PROVIDERS

    def get_current(self) -> IMChannelView | None:
        """Read the current owner-bound Channel without Provider I/O."""

        current = self._store.get()
        return self._to_view(current) if current is not None else None

    def get(self, channel_id: IMChannelId) -> IMChannelView:
        """Read the addressed current Channel within the bound owner slot."""

        return self._to_view(self._load_addressed(channel_id))

    def get_detail(self, channel_id: IMChannelId) -> IMChannelDetailView:
        """Read complete saved credentials for explicit Console response projection."""

        current = self._load_addressed(channel_id)
        credentials = self._credential_codec.load(current.provider, current.encrypted_credentials)
        return IMChannelDetailView(self._to_view(current), credentials)

    def test(self, credentials: IMProviderCredentials) -> None:
        """Validate only submitted credentials without persistence access."""

        self._test_credentials(credentials)

    def test_saved(
        self,
        channel_id: IMChannelId,
        expected_config_version: int,
        credentials: IMCredentialsUpdate,
    ) -> None:
        """Test an edit against one saved snapshot without writing configuration."""

        current = self._load_addressed(channel_id)
        self._require_current_version(current, expected_config_version)
        self._test_credentials(self._merge_credentials(current, credentials))

    def create(self, credentials: IMProviderCredentials) -> IMChannelView:
        """Validate and persist the first Channel after an owner-slot precheck."""

        if self._store.get() is not None:
            raise ChannelAlreadyConfiguredError("IM channel is already configured")

        prepared = self._prepare_configuration(credentials)
        now = self._now()
        channel = self._new_channel(prepared, now)
        try:
            persisted = self._store.write(lambda writer: writer.create(channel))
        except IMChannelAlreadyConfiguredError:
            raise ChannelAlreadyConfiguredError("IM channel is already configured") from None
        return self._to_view(persisted)

    def update(
        self,
        channel_id: IMChannelId,
        expected_config_version: int,
        credentials: IMProviderCredentials | IMCredentialsUpdate,
    ) -> IMChannelView:
        """Merge credential edits while preserving Channel and provider identity."""

        current = self._load_addressed(channel_id)
        self._require_current_version(current, expected_config_version)
        resolved = self._merge_credentials(current, credentials)
        # Encrypt the complete credential document after merging partial updates.
        prepared = self._prepare_configuration(resolved)
        if prepared.provider_tenant_id != current.provider_tenant_id:
            raise ReplacementRequiredError("IM provider tenant replacement is required")

        now = self._now()
        updated = IMChannel(
            id=current.id,
            created_at=current.created_at,
            updated_at=now,
            provider=prepared.provider,
            provider_tenant_id=prepared.provider_tenant_id,
            encrypted_credentials=prepared.encrypted_credentials,
            app_identifier=prepared.app_identifier,
            webhook_id=current.webhook_id,
            config_version=expected_config_version + 1,
            status=IMChannelStatus.CONNECTED,
            status_reason=None,
        )
        try:
            persisted = self._store.write(lambda writer: writer.update(updated, expected_config_version))
        except StaleIMChannelWriteError:
            raise ProviderConfigurationUpdatedError("IM configuration was updated") from None
        return self._to_view(persisted)

    def _merge_credentials(
        self,
        current: IMChannel,
        credentials: IMProviderCredentials | IMCredentialsUpdate,
    ) -> IMProviderCredentials:
        if credentials.provider is not current.provider:
            raise ReplacementRequiredError("IM provider replacement is required")
        if isinstance(
            credentials,
            (
                FeishuCredentials,
                LarkCredentials,
                SlackCredentials,
                DingTalkCredentials,
                MSTeamsCredentials,
                WeComCredentials,
            ),
        ):
            return credentials
        stored = self._credential_codec.load(current.provider, current.encrypted_credentials)
        return merge_im_credentials(stored, credentials)

    def replace(
        self,
        channel_id: IMChannelId,
        expected_config_version: int,
        credentials: IMProviderCredentials,
    ) -> IMChannelView:
        """Replace the current provider installation under an explicit CAS guard."""

        current = self._load_addressed(channel_id)
        self._require_current_version(current, expected_config_version)
        prepared = self._prepare_configuration(credentials)
        now = self._now()
        replacement = self._new_channel(prepared, now)
        try:
            persisted = self._store.write(
                lambda writer: writer.replace(current.id, expected_config_version, replacement)
            )
        except StaleIMChannelWriteError:
            raise ProviderConfigurationUpdatedError("IM configuration was updated") from None
        return self._to_view(persisted)

    def delete(
        self,
        channel_id: IMChannelId,
        expected_config_version: int,
    ) -> IMChannelId:
        """Delete the addressed Channel without Provider or dependent-domain work."""

        current = self._load_addressed(channel_id)
        self._require_current_version(current, expected_config_version)
        try:
            self._store.write(lambda writer: writer.delete(current.id, expected_config_version))
        except StaleIMChannelWriteError:
            raise ProviderConfigurationUpdatedError("IM configuration was updated") from None
        return current.id

    def _prepare_configuration(
        self,
        credentials: IMProviderCredentials,
    ) -> _PreparedIMChannelConfiguration:
        tested = self._test_credentials(credentials)
        provider_tenant_id = tested.provider_tenant_id.strip()
        if not provider_tenant_id:
            raise ValueError("provider tenant id must not be blank")
        app_identifier = self._app_identifier(credentials)
        encrypted_credentials = self._credential_codec.seal(credentials)
        return _PreparedIMChannelConfiguration(
            provider=tested.provider,
            provider_tenant_id=provider_tenant_id,
            encrypted_credentials=encrypted_credentials,
            app_identifier=app_identifier,
        )

    def _test_credentials(
        self,
        credentials: IMProviderCredentials,
    ) -> CredentialTestSuccess:
        """Check resolved credentials outside persistence and reject mismatched provider results."""
        tested = self._check_credentials(credentials)
        if isinstance(tested, CredentialTestFailure):
            raise CredentialTestRejectedError(tested)
        if tested.provider is not credentials.provider:
            raise AssertionError("provider adapter returned a mismatched provider")
        return tested

    @staticmethod
    def _app_identifier(credentials: IMProviderCredentials) -> str:
        if isinstance(credentials, (FeishuCredentials, LarkCredentials)):
            app_identifier = credentials.app_id
        elif isinstance(credentials, (SlackCredentials, DingTalkCredentials, MSTeamsCredentials)):
            app_identifier = credentials.client_id
        elif isinstance(credentials, WeComCredentials):
            app_identifier = credentials.agent_id
        else:
            raise TypeError("unsupported IM provider credentials")

        app_identifier = app_identifier.strip()
        if not app_identifier:
            raise ValueError("app identifier must not be blank")
        return app_identifier

    def _to_view(self, channel: IMChannel) -> IMChannelView:
        webhook_url = (
            self._webhook_url(channel.webhook_id)
            if self._webhook_url is not None and channel.provider.supports_webhook()
            else None
        )
        return IMChannelView(
            id=channel.id,
            created_at=channel.created_at,
            updated_at=channel.updated_at,
            provider=channel.provider,
            status=channel.status,
            status_reason=channel.status_reason,
            app_identifier=channel.app_identifier,
            webhook_url=webhook_url,
            config_version=channel.config_version,
        )

    def _load_addressed(self, channel_id: IMChannelId) -> IMChannel:
        current = self._store.get()
        if current is None or current.id != channel_id:
            raise ChannelNotFoundError("IM channel was not found")
        return current

    @staticmethod
    def _require_current_version(channel: IMChannel, expected_config_version: int) -> None:
        if channel.config_version != expected_config_version:
            raise ProviderConfigurationUpdatedError("IM configuration was updated")

    def _new_channel(
        self,
        prepared: _PreparedIMChannelConfiguration,
        now: NaiveDatetime,
    ) -> IMChannel:
        return IMChannel(
            id=self._new_channel_id(),
            created_at=now,
            updated_at=now,
            provider=prepared.provider,
            provider_tenant_id=prepared.provider_tenant_id,
            encrypted_credentials=prepared.encrypted_credentials,
            app_identifier=prepared.app_identifier,
            webhook_id=self._new_webhook_id(),
            config_version=_INITIAL_CONFIG_VERSION,
            status=IMChannelStatus.CONNECTED,
            status_reason=None,
        )

    @staticmethod
    def _now() -> NaiveDatetime:
        return naive_utc_now()

    @staticmethod
    def _new_channel_id() -> IMChannelId:
        return IMChannelId(str(uuidv7()))

    @staticmethod
    def _new_webhook_id() -> WebhookId:
        return WebhookId(secrets.token_urlsafe(24))
