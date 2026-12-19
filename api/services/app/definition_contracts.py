"""Detached app definition values shared by application queries and persistence."""

from collections.abc import Mapping
from typing import Any, NamedTuple


class AppParameterConfig(NamedTuple):
    features_dict: Mapping[str, Any]
    user_input_form: list[dict[str, Any]]


class AppToolIconSource(NamedTuple):
    provider_type: str
    provider_id: str
    tool_name: str
    provider_icon: str | None


class AppDefinitionSummary(NamedTuple):
    name: str
    description: str | None
    tags: tuple[str, ...]
    mode: str
    author_name: str | None


class AppSiteConfiguration(NamedTuple):
    title: str
    chat_color_theme: str | None
    chat_color_theme_inverted: bool
    icon_type: str | None
    icon: str | None
    icon_background: str | None
    description: str | None
    copyright: str | None
    privacy_policy: str | None
    input_placeholder: str | None
    custom_disclaimer: str | None
    default_language: str
    prompt_public: bool
    show_workflow_steps: bool
    use_icon_as_answer_icon: bool


class AppDefinitionUnavailableError(ValueError):
    """Raised when an app definition is unavailable."""


class AppDefinitionNotPublishedError(AppDefinitionUnavailableError):
    """Raised when a public Agent App has not been published."""


class WebAppParameterConfig(NamedTuple):
    parameters: AppParameterConfig
    default_language: str
    # Non-workflow app modes have no workflow version or personal tool requirements.
    workflow_id: str | None
    requires_end_user_connections: bool
    graph: Mapping[str, Any] | None


class AppRuntimeIdentity(NamedTuple):
    """Detached App ownership and mode for trusted runtime callers."""

    tenant_id: str
    mode: str
