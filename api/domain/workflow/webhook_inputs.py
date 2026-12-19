"""Native webhook request validation against the selected workflow node."""

import math
from collections.abc import Mapping, Sequence
from typing import Any, TypedDict

from domain.workflow.webhook import ContentType, WebhookBodyParameter, WebhookData, WebhookParameter
from graphon.variables.types import ArrayValidation, SegmentType


class WebhookRequestValidationError(ValueError):
    """Only errors deliberately raised for caller input may be exposed to the caller."""


class RawWebhookDataDict(TypedDict):
    method: str
    headers: dict[str, str]
    query_params: dict[str, Any]
    body: dict[str, Any]
    files: dict[str, Any]


def webhook_header_key(name: str) -> str:
    """Normalize header names identically for admission and node output lookup."""
    return name.replace("-", "_").lower()


def webhook_content_type(headers: Mapping[str, str]) -> str:
    """Return the main media type for request headers, defaulting omitted types to JSON."""
    value = headers.get("Content-Type") or headers.get("content-type", "application/json")
    return value.lower().split(";")[0].strip()


def validate_webhook_inputs(raw: RawWebhookDataDict, node: WebhookData) -> RawWebhookDataDict:
    """Given extracted data and a valid node, return typed inputs or raise the first caller error.

    Metadata precedes required headers, query parameters and body fields. Uploaded
    parts remain separate from form fields until validation succeeds.
    """
    method = raw["method"].upper()
    expected = node.method.value.upper()
    if method != expected:
        raise WebhookRequestValidationError(f"HTTP method mismatch. Expected {expected}, got {method}")

    content_type = webhook_content_type(raw["headers"])
    if node.content_type != content_type:
        raise WebhookRequestValidationError(f"Content-type mismatch. Expected {node.content_type}, got {content_type}")

    names = {webhook_header_key(name) for name in raw["headers"]}
    for header in node.headers:
        if header.required and webhook_header_key(header.name) not in names:
            raise WebhookRequestValidationError(f"Required header missing: {header.name}")

    data = raw.copy()
    data["query_params"] = _parameters(raw["query_params"], node.params, content_type=None)
    if node.content_type in (ContentType.TEXT, ContentType.BINARY):
        if any(field.required for field in node.body) and not raw["body"].get("raw"):
            raise WebhookRequestValidationError(f"Required body content missing for {node.content_type} request")
    else:
        data["body"] = _parameters(raw["body"], node.body, content_type=node.content_type, files=raw["files"])
    return data


def _parameters(
    values: dict[str, Any],
    fields: Sequence[WebhookParameter | WebhookBodyParameter],
    *,
    content_type: ContentType | None,
    files: Mapping[str, object] | None = None,
) -> dict[str, Any]:
    """Validate query (no media type) or structured body fields, retaining unconfigured values."""
    result: dict[str, Any] = {}
    configured = {field.name for field in fields}
    for field in fields:
        name = field.name
        if field.type == SegmentType.FILE and content_type == ContentType.FORM_DATA:
            if field.required and (files is None or files.get(name) is None):
                raise WebhookRequestValidationError(f"Required body parameter missing: {name}")
        else:
            if field.required and name not in values:
                label = "parameter" if content_type is None else "body parameter"
                raise WebhookRequestValidationError(f"Required {label} missing: {name}")
            if name in values:
                try:
                    value = values[name]
                    result[name] = (
                        _json_value(value, field.type)
                        if content_type == ContentType.JSON
                        else _form_value(name, value, field.type)
                    )
                except WebhookRequestValidationError as error:
                    raise WebhookRequestValidationError(f"Parameter '{name}' validation failed: {error}") from error
    result.update((name, value) for name, value in values.items() if name not in configured)
    return result


def _form_value(name: str, value: str, kind: SegmentType) -> str | int | float | bool:
    """Convert a query or form string to a supported primitive, rejecting nonfinite numbers."""
    if kind == SegmentType.STRING:
        return value
    if kind == SegmentType.NUMBER:
        try:
            number = float(value)
        except ValueError as error:
            raise WebhookRequestValidationError(f"Cannot convert '{value}' to number") from error
        if not math.isfinite(number):
            raise WebhookRequestValidationError(f"Cannot convert '{value}' to number")
        try:
            # Preserve integers that cannot round-trip through a float.
            return int(value)
        except ValueError:
            return int(number) if number.is_integer() else number
    if kind == SegmentType.BOOLEAN:
        options = {"true": True, "false": False, "1": True, "0": False, "yes": True, "no": False}
        if value.lower() not in options:
            raise WebhookRequestValidationError(f"Cannot convert '{value}' to boolean")
        return options[value.lower()]
    raise WebhookRequestValidationError(f"Unsupported type '{kind}' for form data parameter '{name}'")


def _json_value(value: Any, kind: SegmentType) -> Any:
    """Return a matching JSON value unchanged, rejecting booleans in numeric fields and arrays."""
    if not kind.is_valid(value, array_validation=ArrayValidation.ALL) or (
        (kind == SegmentType.NUMBER and isinstance(value, bool))
        or (kind == SegmentType.ARRAY_NUMBER and isinstance(value, list) and any(isinstance(v, bool) for v in value))
    ):
        labels = {
            SegmentType.ARRAY_STRING: "array of strings",
            SegmentType.ARRAY_NUMBER: "array of numbers",
            SegmentType.ARRAY_BOOLEAN: "array of booleans",
            SegmentType.ARRAY_OBJECT: "array of objects",
        }
        raise WebhookRequestValidationError(f"Expected {labels.get(kind, kind.value)}, got {type(value).__name__}")
    return value
