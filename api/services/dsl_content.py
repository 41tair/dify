"""Shared DSL content size and decoding rules."""

from services.entities.dsl_import_status import ImportMode

DSL_MAX_SIZE = 10 * 1024 * 1024  # 10MB


def dsl_content_size(content: str | bytes) -> int:
    if isinstance(content, bytes):
        return len(content)
    return len(content.encode("utf-8"))


class YamlUrlFetchError(Exception):
    """The document at a link could not be fetched, is too large, is not UTF-8 text, or is empty."""


def required_yaml_source(*, mode: ImportMode, yaml_content: str | None, yaml_url: str | None) -> str:
    """Select the source specified by an OpenAPI import and reject an absent or empty value."""
    source = yaml_url if mode == ImportMode.YAML_URL else yaml_content
    if not source:
        raise ValueError(f"{mode.value.replace('-', '_')} is required when mode is '{mode.value}'")
    return source
