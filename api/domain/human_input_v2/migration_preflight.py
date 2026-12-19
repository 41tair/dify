"""Classify legacy delivery issues without losing their original method and recipient positions."""

from collections.abc import Mapping
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    ValidationError,
)
from pydantic_core import PydanticCustomError

from domain.human_input.delivery import EmailDeliveryMethod, WebAppDeliveryMethod, adapt_human_input_node_data_for_graph
from domain.human_input.node import HumanInputNodeDataFull
from domain.human_input_v2.migration import (
    LegacyDeliveryParseIssue,
    LegacyNodeDataPreflight,
    MigrationBlockerCode,
)
from graphon.entities.base_node_data import DefaultValue
from graphon.entities.exc import DefaultValueTypeError


class _TransportDeliveryMethod(BaseModel):
    """Permissive envelope used only to classify compatibility input."""

    model_config = ConfigDict(extra="allow")

    __pydantic_extra__: dict[str, JsonValue] = Field(init=False)  # pyrefly: ignore[bad-override-mutable-attribute]

    id: str | None = None
    type: str
    enabled: bool = True
    config: JsonValue = Field(default_factory=dict)


def _disabled_email_config_is_historical_default(config: JsonValue) -> bool:
    if not isinstance(config, Mapping):
        return False
    if not set(config).issubset({"recipients", "subject", "body", "debug_mode"}):
        return False
    if "subject" in config and config["subject"] != "":
        return False
    if "body" in config and config["body"] != "":
        return False
    if "debug_mode" in config and config["debug_mode"] is not False:
        return False

    if "recipients" not in config:
        return True
    recipients = config["recipients"]
    if not isinstance(recipients, Mapping):
        return False
    if not set(recipients).issubset({"items", "whole_workspace", "include_bound_group"}):
        return False
    if "items" in recipients and recipients["items"] != []:
        return False
    if "whole_workspace" in recipients and recipients["whole_workspace"] is not False:
        return False
    return "include_bound_group" not in recipients or recipients["include_bound_group"] is False


def _disabled_method_is_configured(method: _TransportDeliveryMethod) -> bool:
    """Only accepted email and webapp methods with historical defaults may be ignored."""
    if method.__pydantic_extra__:
        return True
    if "config" not in method.model_fields_set:
        return False
    if method.type == "email":
        return not _disabled_email_config_is_historical_default(method.config)
    return not isinstance(method.config, Mapping) or bool(method.config)


def _transport_method_value(method: _TransportDeliveryMethod) -> dict[str, JsonValue]:
    method_value = method.model_dump(mode="python")
    if "id" not in method.model_fields_set:
        method_value.pop("id", None)
    return method_value


def _parse_default_values(
    raw_default_values: JsonValue,
) -> tuple[list[DefaultValue] | None, tuple[LegacyDeliveryParseIssue, ...]]:
    if raw_default_values is None:
        return None, ()
    if isinstance(raw_default_values, list):
        try:
            return [DefaultValue.model_validate(raw_default) for raw_default in raw_default_values], ()
        except (ValidationError, DefaultValueTypeError):
            pass
    return (
        None,
        (
            LegacyDeliveryParseIssue(
                code=MigrationBlockerCode.INVALID_DEFAULT_VALUE,
                value="default_value",
            ),
        ),
    )


def _normalize_email_compatibility_aliases(method: _TransportDeliveryMethod) -> dict[str, JsonValue]:
    # Reuse the runtime's historical user_id/whole_workspace normalization.
    normalized = adapt_human_input_node_data_for_graph({"delivery_methods": [_transport_method_value(method)]})
    return TypeAdapter(list[dict[str, JsonValue]]).validate_python(normalized["delivery_methods"])[0]


def _email_configuration_error_field(method: _TransportDeliveryMethod) -> str:
    config = method.config
    if not isinstance(config, Mapping) or not isinstance(config.get("recipients"), Mapping):
        return "recipients"
    if not isinstance(config.get("subject"), str):
        return "subject"
    if not isinstance(config.get("body"), str):
        return "body"
    return "recipients"


type _ParsedMethod = tuple[
    EmailDeliveryMethod | WebAppDeliveryMethod | None,
    tuple[LegacyDeliveryParseIssue, ...],
    tuple[int, ...],
]


def _valid_method_id(method: _TransportDeliveryMethod) -> bool:
    """Allow omitted IDs for historical payloads, but reject explicit nulls and invalid UUIDs."""
    if method.id is None:
        return "id" not in method.model_fields_set
    try:
        UUID(method.id)
    except ValueError:
        return False
    return True


def _recipient_error(recipient: JsonValue) -> MigrationBlockerCode | None:
    """Classify malformed recipients without resolving identities or validating address syntax."""
    if isinstance(recipient, Mapping):
        if recipient.get("type") == "external":
            return None if isinstance(recipient.get("email"), str) else MigrationBlockerCode.INVALID_EMAIL
        if recipient.get("type") == "member":
            return None if isinstance(recipient.get("reference_id"), str) else MigrationBlockerCode.UNRESOLVED_MEMBER
    return MigrationBlockerCode.INVALID_EMAIL_CONFIGURATION


def _parse_method(raw_method: JsonValue, method_position: int) -> _ParsedMethod:
    """Return a canonical method, ordered issues and original positions of retained recipients.

    Unconfigured disabled methods produce no value or issues. Invalid methods never
    enter the canonical model, but their diagnostics keep the submitted position.
    """
    try:
        method = _TransportDeliveryMethod.model_validate(raw_method)
    except ValidationError:
        issue = LegacyDeliveryParseIssue(
            code=MigrationBlockerCode.UNSUPPORTED_DELIVERY_METHOD, method_position=method_position
        )
        return None, (issue,), ()

    def rejected(code: MigrationBlockerCode, value: str) -> _ParsedMethod:
        """Preserve the submitted ID and position when a method cannot be converted."""
        issue = LegacyDeliveryParseIssue(code=code, method_position=method_position, method_id=method.id, value=value)
        return None, (issue,), ()

    if not _valid_method_id(method) or method.type not in {"email", "webapp"}:
        return rejected(MigrationBlockerCode.UNSUPPORTED_DELIVERY_METHOD, method.type)
    if not method.enabled:
        if _disabled_method_is_configured(method):
            return rejected(MigrationBlockerCode.CONFIGURED_DISABLED_METHOD, method.type)
        return None, (), ()
    if method.type == "webapp":
        try:
            return WebAppDeliveryMethod.model_validate(_transport_method_value(method)), (), ()
        except ValidationError:
            return rejected(MigrationBlockerCode.UNSUPPORTED_DELIVERY_METHOD, method.type)

    method_value = _normalize_email_compatibility_aliases(method)
    config = method_value.get("config")
    if not isinstance(config, Mapping):
        return rejected(MigrationBlockerCode.INVALID_EMAIL_CONFIGURATION, "recipients")
    recipients = config.get("recipients")
    if not isinstance(recipients, Mapping):
        return rejected(MigrationBlockerCode.INVALID_EMAIL_CONFIGURATION, "recipients")
    raw_items = recipients.get("items", [])
    if not isinstance(raw_items, list):
        return rejected(MigrationBlockerCode.INVALID_EMAIL_CONFIGURATION, "recipients")

    valid_items: list[JsonValue] = []
    valid_item_positions: list[int] = []
    issues: list[LegacyDeliveryParseIssue] = []
    for position, recipient in enumerate(raw_items):
        code = _recipient_error(recipient)
        if code is None:
            valid_items.append(recipient)
            valid_item_positions.append(position)
        else:
            issues.append(
                LegacyDeliveryParseIssue(
                    code=code,
                    method_position=method_position,
                    method_id=method.id,
                    value="recipients" if code == MigrationBlockerCode.INVALID_EMAIL_CONFIGURATION else None,
                    recipient_position=position,
                )
            )

    normalized_method_value = {
        **method_value,
        "config": {
            **config,
            "recipients": {
                **recipients,
                "items": valid_items,
            },
        },
    }
    try:
        return (
            EmailDeliveryMethod.model_validate(normalized_method_value),
            tuple(issues),
            tuple(valid_item_positions),
        )
    except ValidationError:
        issues.append(
            LegacyDeliveryParseIssue(
                code=MigrationBlockerCode.INVALID_EMAIL_CONFIGURATION,
                method_position=method_position,
                method_id=method.id,
                value=_email_configuration_error_field(method),
            )
        )
        return None, tuple(issues), ()


def parse_legacy_node_data(raw_node_data: object) -> LegacyNodeDataPreflight:
    """Normalize historical aliases and return typed issues, raising for invalid v1 authoring fields."""
    node_value = TypeAdapter(dict[str, JsonValue]).validate_python(raw_node_data)
    if node_value.get("version", "1") != "1":
        raise PydanticCustomError("unsupported_version", 'version must be "1"')
    default_value, default_value_issues = _parse_default_values(node_value.get("default_value"))
    raw_methods = TypeAdapter(list[JsonValue]).validate_python(node_value.get("delivery_methods", []))
    delivery_methods: list[EmailDeliveryMethod | WebAppDeliveryMethod] = []
    method_positions: list[int] = []
    recipient_positions: list[tuple[int, ...]] = []
    issues = list(default_value_issues)
    for method_position, raw_method in enumerate(raw_methods):
        method, method_issues, method_recipient_positions = _parse_method(raw_method, method_position)
        if method is not None:
            delivery_methods.append(method)
            method_positions.append(method_position)
            recipient_positions.append(method_recipient_positions)
        issues.extend(method_issues)

    # text_input predates the shared paragraph model. Normalize only this alias;
    # the formal discriminated union owns every current input and field constraint.
    raw_inputs = node_value.get("inputs")
    if isinstance(raw_inputs, list):
        node_value["inputs"] = [
            {**input_value, "type": "paragraph"}
            if isinstance(input_value, dict) and input_value.get("type") == "text_input"
            else input_value
            for input_value in raw_inputs
        ]
    canonical_node_data = HumanInputNodeDataFull.model_validate(
        {
            **node_value,
            "default_value": default_value,
            "delivery_methods": delivery_methods,
        }
    )
    return LegacyNodeDataPreflight(
        node_data=canonical_node_data,
        method_positions=tuple(method_positions),
        recipient_positions=tuple(recipient_positions),
        issues=tuple(issues),
    )
