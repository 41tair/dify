"""Application service for reading an app's externally visible definition."""

import json
from collections.abc import Callable, Sequence
from typing import Any, Protocol

from pydantic import Field

from machinery.context import AppRequestContext
from runtime_contracts.agent_app import AgentAppGeneratorError, AgentAppNotPublishedError
from runtime_contracts.tools.labels import emoji_icon_adapter
from services.app.definition_contracts import (
    AppDefinitionNotPublishedError,
    AppDefinitionSummary,
    AppDefinitionUnavailableError,
    AppParameterConfig,
    AppSiteConfiguration,
    AppToolIconSource,
    WebAppParameterConfig,
)
from services.app.parameters import (
    AppParameterLimits,
    AppParametersDict,
    WebLoginSettings,
    get_parameters_from_feature_dict,
)
from services.end_user_connections.errors import ConnectionError
from services.end_user_connections.revision import ConnectionRevisions
from services.plugin.catalog_contracts import CatalogRequestError
from services.workflow.tool_credentials import (
    ToolConnectionRequirement,
    get_tool_connection_requirements,
)


class WebAppConnectionRequirement(ToolConnectionRequirement):
    provider_label: str = Field(
        description="Tool provider display name in the WebApp's configured language, falling back to English."
    )
    plugin_unique_identifier: str = Field(description="Exact plugin artifact recorded in connection_revision.")
    verified: bool = Field(description="Whether Dify verified this exact plugin artifact.")
    icon: str = Field(description="Plugin icon URL, using the Integrations asset endpoint.")
    icon_dark: str | None = Field(description="Dark plugin icon URL; null when the plugin has no dark icon.")


class WebAppParametersDict(AppParametersDict):
    connection_revision: str | None
    requires_end_user_connections: bool
    connection_requirements: tuple[WebAppConnectionRequirement, ...]


class WebBootstrapParameters(WebAppParametersDict, WebLoginSettings):
    """Only public Web bootstrap adds sign-in settings."""


class AppDefinitionQuery(Protocol):
    def get_mode(self, app_id: str) -> str | None: ...

    def get_published_parameter_config(self, context: AppRequestContext) -> AppParameterConfig | None: ...

    def get_web_parameter_config(self, app_id: str, tenant_id: str) -> WebAppParameterConfig | None: ...

    def get_tool_icon_sources(self, context: AppRequestContext) -> Sequence[AppToolIconSource] | None: ...

    def get_summary(self, context: AppRequestContext) -> AppDefinitionSummary | None: ...

    def get_site_configuration(self, context: AppRequestContext) -> AppSiteConfiguration | None: ...


_API_TOOL_FALLBACK_ICON = {"background": "#252525", "content": "\ud83d\ude01"}


class AppDefinitionQueryService:
    def __init__(
        self,
        *,
        definitions: AppDefinitionQuery,
        parameter_limits: Callable[[], AppParameterLimits],
        web_login: Callable[[], WebLoginSettings],
        builtin_icon_url_prefix: str,
        connection_revisions: ConnectionRevisions,
        plugin_verified: Callable[[str, str], bool],
        plugin_readme: Callable[[str, str, str], str],
        plugin_asset: Callable[[str, str, str], bytes],
    ) -> None:
        self._parameter_limits = parameter_limits
        self._web_login = web_login
        self._definitions = definitions
        self._connection_revisions = connection_revisions
        self._builtin_icon_url_prefix = builtin_icon_url_prefix
        self._plugin_verified = plugin_verified
        self._plugin_readme = plugin_readme
        self._plugin_asset = plugin_asset

    def get_mode(self, app_id: str) -> str:
        mode = self._definitions.get_mode(app_id)
        if mode is None:
            raise AppDefinitionUnavailableError("App not found")
        return mode

    def get_public_parameters(self, context: AppRequestContext) -> AppParametersDict:
        """Read public parameters, using the published Soul for Agent Apps."""
        try:
            config = self._definitions.get_published_parameter_config(context)
        except AgentAppNotPublishedError:
            raise AppDefinitionNotPublishedError from None
        except AgentAppGeneratorError:
            raise AppDefinitionUnavailableError from None

        return self._map_parameters(config)

    def get_web_bootstrap_parameters(self, app_id: str, tenant_id: str) -> WebBootstrapParameters:
        """Resolve a published definition before adding deployment login options."""
        return {**self.get_web_parameters(app_id, tenant_id), **self._web_login()}

    def get_web_parameters(self, app_id: str, tenant_id: str) -> WebAppParametersDict:
        """Read inputs and connection requirements from one published definition."""
        try:
            config = self._definitions.get_web_parameter_config(app_id, tenant_id)
        except AgentAppNotPublishedError:
            raise AppDefinitionNotPublishedError from None
        except AgentAppGeneratorError:
            raise AppDefinitionUnavailableError from None
        if config is None:
            raise AppDefinitionUnavailableError()
        try:
            requirements = get_tool_connection_requirements(config.graph) if config.graph is not None else ()
            revision, providers = (
                self._connection_revisions.resolve(tenant_id, app_id, config.graph)
                if config.workflow_id is not None and config.graph is not None
                else (None, ())
            )
            providers_by_name = {provider.provider: provider for provider in providers}
            verified_by_provider = {
                provider.provider: self._plugin_verified(tenant_id, provider.plugin_unique_identifier)
                for provider in providers
            }
            web_requirements = []
            for requirement in requirements:
                metadata = providers_by_name[requirement.provider]
                provider_labels = {
                    "en-US": metadata.provider_label.en_US,
                    "zh-Hans": metadata.provider_label.zh_Hans,
                    "pt-BR": metadata.provider_label.pt_BR,
                    "ja-JP": metadata.provider_label.ja_JP,
                }
                web_requirements.append(
                    WebAppConnectionRequirement(
                        **requirement.model_dump(),
                        provider_label=provider_labels.get(config.default_language) or metadata.provider_label.en_US,
                        plugin_unique_identifier=metadata.plugin_unique_identifier,
                        verified=verified_by_provider[requirement.provider],
                        icon=metadata.icon,
                        icon_dark=metadata.icon_dark,
                    )
                )
        except (KeyError, TypeError, ValueError, ConnectionError):
            raise AppDefinitionUnavailableError() from None
        return {
            **self._map_parameters(config.parameters),
            "connection_revision": revision,
            "requires_end_user_connections": config.requires_end_user_connections,
            "connection_requirements": tuple(web_requirements),
        }

    def get_web_plugin_readme(self, app_id: str, tenant_id: str, plugin_unique_identifier: str, language: str) -> str:
        """Only expose documentation for this App's published personal tool providers."""
        self._require_web_plugin(app_id, tenant_id, plugin_unique_identifier)
        return self._plugin_readme(tenant_id, plugin_unique_identifier, language)

    def get_web_plugin_asset(self, app_id: str, tenant_id: str, plugin_unique_identifier: str, file_name: str) -> bytes:
        """Read an asset relative to the authorized plugin's packaged _assets directory."""
        self._require_web_plugin(app_id, tenant_id, plugin_unique_identifier)
        if (
            any(part in {"", ".", ".."} for part in file_name.split("/"))
            or "\\" in file_name
            or any(ord(character) < 32 or ord(character) == 127 for character in file_name)
        ):
            raise ValueError("Invalid plugin asset filename.")
        try:
            return self._plugin_asset(tenant_id, plugin_unique_identifier, file_name)
        except (ValueError, CatalogRequestError):
            raise AppDefinitionUnavailableError() from None

    def _require_web_plugin(self, app_id: str, tenant_id: str, plugin_unique_identifier: str) -> None:
        parameters = self.get_web_parameters(app_id, tenant_id)
        if not any(
            requirement.plugin_unique_identifier == plugin_unique_identifier
            for requirement in parameters["connection_requirements"]
        ):
            raise AppDefinitionUnavailableError()

    def _map_parameters(self, config: AppParameterConfig | None) -> AppParametersDict:
        if config is None:
            raise AppDefinitionUnavailableError

        return get_parameters_from_feature_dict(
            limits=self._parameter_limits(),
            features_dict=config.features_dict,
            user_input_form=config.user_input_form,
        )

    def get_tool_icons(self, context: AppRequestContext) -> dict[str, Any]:
        """Return icons visible to the admitted app, falling back for unreadable API providers."""
        tools = self._definitions.get_tool_icon_sources(context)
        if tools is None:
            raise AppDefinitionUnavailableError("App not found")

        tool_icons: dict[str, Any] = {}
        for tool in tools:
            if tool.provider_type == "builtin":
                tool_icons[tool.tool_name] = self._builtin_icon_url_prefix + tool.provider_id + "/icon"
            elif tool.provider_type == "api":
                try:
                    if tool.provider_icon is None:
                        raise ValueError("API tool provider not found")
                    icon = json.loads(tool.provider_icon)
                    tool_icons[tool.tool_name] = (
                        icon if isinstance(icon, str) else emoji_icon_adapter.validate_python(icon)
                    )
                except (TypeError, ValueError):
                    tool_icons[tool.tool_name] = _API_TOOL_FALLBACK_ICON.copy()

        return tool_icons

    def get_summary(self, context: AppRequestContext) -> AppDefinitionSummary:
        """Return the scoped public summary or raise if the app is unavailable."""
        summary = self._definitions.get_summary(context)
        if summary is None:
            raise AppDefinitionUnavailableError("App not found")
        return summary

    def get_site_configuration(self, context: AppRequestContext) -> AppSiteConfiguration:
        """Return the scoped site settings or raise when the app or site is missing."""
        configuration = self._definitions.get_site_configuration(context)
        if configuration is None:
            raise AppDefinitionUnavailableError("Site not found")
        return configuration
