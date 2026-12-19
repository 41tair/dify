"""Application owner for the complete workspace Email configuration lifecycle."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Protocol

from pydantic import NaiveDatetime

from domain.human_input_v2.channel_credentials import ChannelEncryptedCredentials
from domain.human_input_v2.email_channel import (
    EmailChannelConfiguration,
    EmailChannelView,
    EmailConfigurationSnapshot,
    ResendCandidate,
    ResendCredentials,
)
from domain.human_input_v2.entities import EmailProviderType
from domain.human_input_v2.values import AccountId, EmailProviderId, TenantId, WorkspaceScope
from libs.datetime_utils import naive_utc_now
from libs.uuid_utils import uuidv7
from services.human_input_v2.credential_update import ResendChannelUpdate, updated_value
from services.human_input_v2.email_channel_contracts import (
    CreateEmailConfigurationStatus,
    DeleteEmailConfigurationStatus,
    EmailChannelRepository,
    EmailProviderOperationError,
    EmailProviderValidationError,
    UpdateEmailConfigurationStatus,
)
from services.human_input_v2.errors import (
    ChannelAlreadyConfiguredError,
    ChannelNotFoundError,
    ChannelProviderError,
    ProviderConfigurationUpdatedError,
    ProviderFailureKind,
    UnexpectedChannelProviderError,
)

_INVALID_CREDENTIALS_DESCRIPTION = "The submitted credentials are invalid."
_CONNECTION_FAILURE_DESCRIPTION = "The provider connection could not be established."


class _ResendProviderGateway(Protocol):
    """Provider I/O required by the Resend management use cases."""

    def send_test(self, candidate: ResendCandidate) -> None:
        """Verify the candidate through exactly one test delivery."""
        ...


class HumanInputEmailChannelManagementService:
    """Own Resend test delivery, protection, singleton persistence, and CAS."""

    def __init__(
        self,
        provider_gateway: _ResendProviderGateway,
        *,
        repository: EmailChannelRepository,
        seal: Callable[[TenantId, ResendCredentials], ChannelEncryptedCredentials],
        load: Callable[[TenantId, ChannelEncryptedCredentials], ResendCredentials],
        clock: Callable[[], NaiveDatetime] = naive_utc_now,
        id_factory: Callable[[], str] = lambda: str(uuidv7()),
    ) -> None:
        """Inject tenant-scoped storage and credential protection. Construction performs no I/O."""
        self._repository = repository
        self._seal = seal
        self._load = load
        self._provider_gateway = provider_gateway
        self._clock = clock
        self._id_factory = id_factory

    def available_providers(self) -> tuple[EmailProviderType, ...]:
        return (EmailProviderType.RESEND,)

    def get_current(self, scope: WorkspaceScope) -> EmailChannelView | None:
        configuration = self._repository.load(scope.id)
        return self._view(configuration) if configuration is not None else None

    def get(self, scope: WorkspaceScope, channel_id: EmailProviderId) -> EmailChannelView:
        configuration = self._load_addressed(scope, channel_id)
        return self._view(configuration)

    def test(
        self,
        scope: WorkspaceScope,
        candidate: ResendCandidate,
    ) -> None:
        del scope
        self._send_test(candidate)

    def test_saved(
        self,
        scope: WorkspaceScope,
        channel_id: EmailProviderId,
        expected_revision: EmailConfigurationSnapshot,
        credentials: ResendChannelUpdate,
    ) -> None:
        """Test the merged saved snapshot without persisting submitted edits."""

        current = self._load_addressed(scope, channel_id)
        self._ensure_current_revision(current, expected_revision)
        self._send_test(self._merge_candidate(current, credentials))

    def create(
        self,
        scope: WorkspaceScope,
        actor_account_id: AccountId | None,
        candidate: ResendCandidate,
    ) -> EmailChannelView:
        """Seal the tenant credentials and commit the first configuration or report a slot conflict."""
        if self._repository.load(scope.id) is not None:
            raise ChannelAlreadyConfiguredError("email channel is already configured")

        encrypted_credentials = self._seal(scope.id, candidate.credentials)
        now = self._clock()
        configuration = EmailChannelConfiguration(
            id=EmailProviderId(self._id_factory()),
            tenant_id=scope.id,
            sender_email=candidate.sender_email,
            sender_name=candidate.sender_name,
            encrypted_credentials=encrypted_credentials,
            configured_by_account_id=actor_account_id,
            created_at=now,
            updated_at=now,
        )
        create_result = self._repository.create(configuration)
        if create_result.status is CreateEmailConfigurationStatus.CONFLICT or create_result.configuration is None:
            raise ChannelAlreadyConfiguredError("email channel is already configured")
        return self._view(create_result.configuration)

    def update(
        self,
        scope: WorkspaceScope,
        channel_id: EmailProviderId,
        expected_revision: EmailConfigurationSnapshot,
        actor_account_id: AccountId | None,
        candidate: ResendCandidate | ResendChannelUpdate,
    ) -> EmailChannelView:
        """Merge only the addressed revision, then commit under the same ID and version guard."""
        current = self._load_addressed(scope, channel_id)
        self._ensure_current_revision(current, expected_revision)
        if isinstance(candidate, ResendChannelUpdate):
            candidate = self._merge_candidate(current, candidate)
        replacement = replace(
            current,
            sender_email=candidate.sender_email,
            sender_name=candidate.sender_name,
            encrypted_credentials=self._seal(scope.id, candidate.credentials),
            configured_by_account_id=actor_account_id,
        )
        update_result = self._repository.update(
            replacement,
            expected=expected_revision,
            now=self._clock(),
        )
        if update_result.status is UpdateEmailConfigurationStatus.STALE or update_result.configuration is None:
            raise ProviderConfigurationUpdatedError("email configuration was updated")
        return self._view(update_result.configuration)

    def _merge_candidate(
        self,
        current: EmailChannelConfiguration,
        credentials: ResendChannelUpdate,
    ) -> ResendCandidate:
        """Resolve retained fields against the checked snapshot without storing the submitted changes."""
        saved = self._load(current.tenant_id, current.encrypted_credentials)
        return ResendCandidate(
            sender_email=updated_value(credentials.sender_email, current.sender_email),
            sender_name=updated_value(credentials.sender_name, current.sender_name),
            credentials=ResendCredentials.model_construct(
                api_key=updated_value(credentials.credentials.api_key, saved.api_key)
            ),
        )

    def delete(
        self,
        scope: WorkspaceScope,
        channel_id: EmailProviderId,
        expected_revision: EmailConfigurationSnapshot,
    ) -> EmailProviderId:
        """Remove the addressed tenant revision or reject a missing or stale configuration."""
        current = self._load_addressed(scope, channel_id)
        self._ensure_current_revision(current, expected_revision)
        delete_result = self._repository.delete(scope.id, expected=expected_revision)
        if delete_result.status is not DeleteEmailConfigurationStatus.DELETED:
            raise ProviderConfigurationUpdatedError("email configuration was updated")
        return current.id

    def _send_test(self, candidate: ResendCandidate) -> None:
        try:
            self._provider_gateway.send_test(candidate)
        except EmailProviderValidationError as error:
            raise ChannelProviderError(
                ProviderFailureKind.INVALID_CREDENTIALS,
                _INVALID_CREDENTIALS_DESCRIPTION,
                provider_error_code=error.provider_error_code,
                http_status=error.http_status,
            ) from None
        except EmailProviderOperationError as error:
            raise ChannelProviderError(
                ProviderFailureKind.CONNECTION_FAILURE,
                _CONNECTION_FAILURE_DESCRIPTION,
                provider_error_code=error.provider_error_code,
                http_status=error.http_status,
            ) from None
        except Exception:
            # Provider exceptions can contain request bodies or credentials, so this
            # boundary deliberately discards both the message and exception chain.
            raise UnexpectedChannelProviderError() from None

    def _load_addressed(
        self,
        scope: WorkspaceScope,
        channel_id: EmailProviderId,
    ) -> EmailChannelConfiguration:
        current = self._repository.load(scope.id)
        if current is None or current.id != channel_id:
            raise ChannelNotFoundError("email channel was not found")
        return current

    @staticmethod
    def _ensure_current_revision(
        current: EmailChannelConfiguration,
        expected_revision: EmailConfigurationSnapshot,
    ) -> None:
        if expected_revision != current.snapshot:
            raise ProviderConfigurationUpdatedError("email configuration was updated")

    @staticmethod
    def _view(configuration: EmailChannelConfiguration) -> EmailChannelView:
        return EmailChannelView(
            id=configuration.id,
            provider=configuration.provider,
            created_at=configuration.created_at,
            updated_at=configuration.updated_at,
            sender_name=configuration.sender_name,
            sender_email=str(configuration.sender_email),
            revision=configuration.snapshot,
        )


__all__ = ["HumanInputEmailChannelManagementService"]
