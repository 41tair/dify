"""Use cases for provider settings, credential visibility, balancing and checkout."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol, TypedDict

from graphon.model_runtime.entities.model_entities import ModelType
from runtime_contracts.provider_entities import CredentialConfiguration, DefaultModelSetting
from services.credentials.query import ModelCredentialRecord
from services.model_provider.catalog import VisibleCredentials


class LoadBalancingConfigSummaryDict(TypedDict):
    id: str
    name: str
    credentials: dict[str, str | bool]
    credential_id: str | None
    enabled: bool
    in_cooldown: bool
    ttl: int


class ModelCredentials(VisibleCredentials, Protocol):
    def list_custom_model_credentials(
        self, tenant_id: str, provider: str, model_type: str, model: str
    ) -> Sequence[ModelCredentialRecord]: ...


class Balancing(Protocol):
    def get_load_balancing_configs(
        self, tenant_id: str, provider: str, model: str, model_type: str, *, config_from: str
    ) -> tuple[bool, list[LoadBalancingConfigSummaryDict]]: ...
    def update_load_balancing_configs(
        self,
        tenant_id: str,
        provider: str,
        model: str,
        model_type: str,
        configs: list[dict[str, object]],
        config_from: str,
    ) -> None: ...
    def enable_model_load_balancing(self, tenant_id: str, provider: str, model: str, model_type: str) -> None: ...
    def disable_model_load_balancing(self, tenant_id: str, provider: str, model: str, model_type: str) -> None: ...
    def validate_load_balancing_credentials(
        self,
        tenant_id: str,
        provider: str,
        model: str,
        model_type: str,
        credentials: Mapping[str, str | bool],
        *,
        config_id: str | None = None,
    ) -> None: ...


class ProviderSettings(Protocol):
    def model_enabled(self, tenant_id: str, provider: str, model_type: ModelType, model: str) -> bool: ...
    def get_provider_credential(
        self, tenant_id: str, provider: str, credential_id: str | None = None
    ) -> dict[str, object] | None: ...
    def validate_provider_credentials(self, tenant_id: str, provider: str, credentials: dict[str, object]) -> None: ...
    def create_provider_credential(
        self, tenant_id: str, provider: str, credentials: dict[str, object], credential_name: str | None
    ) -> str: ...
    def update_provider_credential(
        self,
        tenant_id: str,
        provider: str,
        credentials: dict[str, object],
        credential_id: str,
        credential_name: str | None,
    ) -> None: ...
    def remove_provider_credential(self, tenant_id: str, provider: str, credential_id: str) -> None: ...
    def switch_active_provider_credential(self, tenant_id: str, provider: str, credential_id: str) -> None: ...
    def get_model_credential(
        self, tenant_id: str, provider: str, model_type: str, model: str, credential_id: str | None
    ) -> dict[str, object] | None: ...
    def validate_model_credentials(
        self, tenant_id: str, provider: str, model_type: str, model: str, credentials: dict[str, object]
    ) -> None: ...
    def create_model_credential(
        self,
        tenant_id: str,
        provider: str,
        model_type: str,
        model: str,
        credentials: dict[str, object],
        credential_name: str | None,
    ) -> str: ...
    def update_model_credential(
        self,
        tenant_id: str,
        provider: str,
        model_type: str,
        model: str,
        credentials: dict[str, object],
        credential_id: str,
        credential_name: str | None,
    ) -> None: ...
    def remove_model_credential(
        self, tenant_id: str, provider: str, model_type: str, model: str, credential_id: str
    ) -> None: ...
    def switch_active_custom_model_credential(
        self, tenant_id: str, provider: str, model_type: str, model: str, credential_id: str
    ) -> None: ...
    def add_model_credential_to_model_list(
        self, tenant_id: str, provider: str, model_type: str, model: str, credential_id: str
    ) -> None: ...
    def remove_model(self, tenant_id: str, provider: str, model_type: str, model: str) -> None: ...
    def initialize_default_llm(self, tenant_id: str) -> None: ...
    def update_default_model_of_model_type(
        self, tenant_id: str, model_type: str, provider: str, model: str
    ) -> None: ...
    def update_default_models(self, tenant_id: str, model_settings: Sequence[DefaultModelSetting]) -> None: ...
    def switch_preferred_provider(self, tenant_id: str, provider: str, preferred_provider_type: str) -> None: ...
    def enable_model(self, tenant_id: str, provider: str, model: str, model_type: str) -> None: ...
    def disable_model(self, tenant_id: str, provider: str, model: str, model_type: str) -> None: ...


class DesiredEntry(Protocol):
    @property
    def enabled(self) -> bool: ...
    @property
    def credential_id(self) -> str | None: ...


def replacement_configs(
    current: Sequence[LoadBalancingConfigSummaryDict], entries: Sequence[DesiredEntry]
) -> list[dict[str, object]]:
    """Translate desired load-balancing entries into the config dicts the service replaces by.

    Reuses the existing config id for each credential (and the inherit row for
    a null credential_id) so a replace does not delete and recreate rows it
    keeps. Entries without a matching row become new configs; rows not listed
    are deleted by the service.
    """
    by_credential = {config["credential_id"]: config for config in current if config["credential_id"]}
    inherit = next((config for config in current if config["name"] == "__inherit__"), None)
    configs: list[dict[str, object]] = []
    for entry in entries:
        if entry.credential_id is None:
            config: dict[str, object] = {"name": "__inherit__", "enabled": entry.enabled}
            if inherit:
                config["id"] = inherit["id"]
        elif existing := by_credential.get(entry.credential_id):
            config = {
                "id": existing["id"],
                "name": existing["name"],
                "credential_id": entry.credential_id,
                "enabled": entry.enabled,
            }
        else:
            # The service overwrites name with the credential's own name.
            config = {"name": entry.credential_id, "credential_id": entry.credential_id, "enabled": entry.enabled}
        configs.append(config)
    return configs


@dataclass(frozen=True, slots=True)
class ModelState:
    enabled: bool
    balanced: bool
    configs: list[LoadBalancingConfigSummaryDict]


@dataclass(frozen=True, slots=True)
class ModelSettingsService:
    """Workspace administration after admission. All inputs are detached identities and validated payloads."""

    providers: ProviderSettings
    balancing: Balancing
    credentials: ModelCredentials
    payment_link: Callable[[str, str, str, str], str]

    def checkout(self, tenant_id: str, account_id: str, email: str, provider: str) -> str:
        """Reject unsupported checkout providers before making the generated Billing call."""
        if provider != "anthropic":
            raise ValueError(f"provider name {provider} is invalid")
        return self.payment_link(provider, tenant_id, account_id, email)

    def provider_credentials(self, tenant_id: str, provider: str, actor_id: str) -> Sequence[ModelCredentialRecord]:
        """Restrict provider credentials to the admitted actor, including administrators."""
        return self.credentials.list_models(workspace_id=tenant_id, provider=provider, actor_id=actor_id)

    def custom_credentials(
        self, tenant_id: str, provider: str, model_type: str, model: str
    ) -> Sequence[ModelCredentialRecord]:
        """Scope custom credential names by workspace, provider, model and type."""
        return self.credentials.list_custom_model_credentials(tenant_id, provider, model_type, model)

    def credential_details(
        self,
        tenant_id: str,
        provider: str,
        model_type: str,
        model: str,
        credential_id: str | None,
        config_from: str,
        actor_id: str,
    ) -> dict[str, object]:
        """Resolve the masked key, balancing entries and available names in the console's lookup order."""
        current = (
            self.providers.get_model_credential(
                tenant_id=tenant_id, provider=provider, model_type=model_type, model=model, credential_id=credential_id
            )
            or {}
        )
        enabled, configs = self.balancing.get_load_balancing_configs(
            tenant_id=tenant_id, provider=provider, model=model, model_type=model_type, config_from=config_from
        )
        visible = (
            self.provider_credentials(tenant_id, provider, actor_id)
            if config_from == "predefined-model"
            else self.custom_credentials(tenant_id, provider, model_type, model)
        )
        values = current.get("credentials")
        return {
            "credentials": values if isinstance(values, dict) else {},
            "current_credential_id": current.get("current_credential_id"),
            "current_credential_name": current.get("current_credential_name"),
            "load_balancing": {"enabled": enabled, "configs": configs},
            "available_credentials": [
                CredentialConfiguration(credential_id=credential.id, credential_name=credential.name)
                for credential in visible
            ],
        }

    def configure(
        self,
        tenant_id: str,
        provider: str,
        model_type: str,
        model: str,
        config_from: str,
        credential_id: str | None,
        configs: list[dict[str, object]] | None,
        balanced: bool | None,
    ) -> None:
        """The console switches a custom credential first and leaves empty balancing lists untouched."""
        if config_from == "custom-model":
            if not credential_id:
                raise ValueError("credential_id is required when configuring a custom-model")
            self.providers.switch_active_custom_model_credential(
                tenant_id=tenant_id, provider=provider, model_type=model_type, model=model, credential_id=credential_id
            )
        if configs:
            self._replace_balancing(tenant_id, provider, model_type, model, config_from, configs, bool(balanced))

    def _replace_balancing(
        self,
        tenant_id: str,
        provider: str,
        model_type: str,
        model: str,
        config_from: str,
        configs: list[dict[str, object]],
        balanced: bool,
    ) -> None:
        """Save entries before toggling balancing so enablement checks see the replacement rows."""
        self.balancing.update_load_balancing_configs(
            tenant_id=tenant_id,
            provider=provider,
            model=model,
            model_type=model_type,
            configs=configs,
            config_from=config_from,
        )
        toggle = self.balancing.enable_model_load_balancing if balanced else self.balancing.disable_model_load_balancing
        toggle(tenant_id=tenant_id, provider=provider, model=model, model_type=model_type)

    def describe(
        self, tenant_id: str, provider: str, model_type: ModelType, model: str, config_from: str
    ) -> ModelState:
        """Require an installed provider and return the saved flags with its ordered entries."""
        enabled = self.providers.model_enabled(tenant_id, provider, model_type, model)
        balanced, configs = self.balancing.get_load_balancing_configs(
            tenant_id=tenant_id, provider=provider, model=model, model_type=model_type.value, config_from=config_from
        )
        return ModelState(enabled, balanced, configs)

    def replace(
        self,
        tenant_id: str,
        provider: str,
        model_type: ModelType,
        model: str,
        config_from: str,
        enabled: bool,
        balanced: bool,
        entries: Sequence[DesiredEntry],
    ) -> None:
        """OpenAPI replaces even empty lists and updates model availability after balancing."""
        _, current = self.balancing.get_load_balancing_configs(
            tenant_id=tenant_id, provider=provider, model=model, model_type=model_type.value, config_from=config_from
        )
        self._replace_balancing(
            tenant_id, provider, model_type.value, model, config_from, replacement_configs(current, entries), balanced
        )
        toggle = self.providers.enable_model if enabled else self.providers.disable_model
        toggle(tenant_id=tenant_id, provider=provider, model=model, model_type=model_type.value)
