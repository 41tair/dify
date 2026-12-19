"""Adapt workflow pause payloads and dynamic input options to form reads."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from core.workflow.human_input_adapter import (
    BoundRecipient,
    DeliveryChannelConfig,
    EmailDeliveryMethod,
    EmailRecipients,
)
from core.workflow.nodes.human_input.entities import FormInputConfig, SelectInputConfig
from core.workflow.nodes.human_input.pause_reason import (
    DifyHITLEventType,
    HumanInputRequired,
    PauseReason,
)
from domain.human_input.enums import ValueSourceType
from domain.human_input.recipients import FormDisposition
from graphon.runtime.runtime_state_protocol import ReadOnlyVariablePool
from graphon.variables import ArrayStringSegment


def enrich_human_input_pause_reasons(
    reasons: Sequence[Mapping[str, Any]],
    *,
    dispositions_by_form_id: Mapping[str, FormDisposition],
    expiration_times_by_form_id: Mapping[str, int],
) -> list[dict[str, Any]]:
    """Copy pause reasons, enriching only known HITL fields without modifying persisted payloads."""
    enriched: list[dict[str, Any]] = []
    for reason in reasons:
        updated = dict(reason)
        if updated.get("TYPE") == DifyHITLEventType.HUMAN_INPUT_REQUIRED:
            form_id = updated.get("form_id")
            if isinstance(form_id, str):
                disposition = dispositions_by_form_id.get(form_id)
                updated["form_token"] = disposition.form_token if disposition else None
                updated["approval_channels"] = list(disposition.approval_channels) if disposition else []
                expiration_time = expiration_times_by_form_id.get(form_id)
                if expiration_time is not None:
                    updated["expiration_time"] = expiration_time
        enriched.append(updated)
    return enriched


def resolve_variable_select_input_options(
    inputs: Sequence[FormInputConfig],
    *,
    variable_pool: ReadOnlyVariablePool | None,
) -> list[FormInputConfig]:
    """Resolve variable-backed select options to runtime values."""

    # Convert variable-backed options into a self-contained constant source so
    # downstream callers do not need the runtime variable pool or selector.
    if variable_pool is None:
        return list(inputs)
    return [_resolve_options(form_input, variable_pool) for form_input in inputs]


def resolve_form_input_options(
    inputs: Sequence[FormInputConfig], *, variable_pool: ReadOnlyVariablePool | None
) -> list[FormInputConfig]:
    """Freeze select options for display and validation. Missing variables retain only the declared fallback."""
    inputs = resolve_variable_select_input_options(inputs, variable_pool=variable_pool)
    return [
        form_input.model_copy(
            update={
                "option_source": form_input.option_source.model_copy(
                    update={"type": ValueSourceType.CONSTANT, "selector": ()}
                )
            }
        )
        if isinstance(form_input, SelectInputConfig) and form_input.option_source.type == ValueSourceType.VARIABLE
        else form_input
        for form_input in inputs
    ]


def _resolve_options(form_input: FormInputConfig, pool: ReadOnlyVariablePool) -> FormInputConfig:
    """Leave absent selectors untouched, freeze string arrays and reject incompatible runtime values."""
    if not isinstance(form_input, SelectInputConfig) or form_input.option_source.type != ValueSourceType.VARIABLE:
        return form_input
    options = pool.get(form_input.option_source.selector)
    if options is None:
        return form_input
    if not isinstance(options, ArrayStringSegment):
        raise TypeError(f"expected ArrayStringSegment, got {type(options)}")
    source = form_input.option_source.model_copy(
        update={"type": ValueSourceType.CONSTANT, "selector": (), "value": options.value}
    )
    return form_input.model_copy(update={"option_source": source})


def resolve_human_input_pause_reason_inputs(
    reasons: Sequence[PauseReason],
    *,
    variable_pool: ReadOnlyVariablePool | None,
) -> list[PauseReason]:
    """Resolve only HITL inputs against an available runtime pool and keep every other reason unchanged."""
    if variable_pool is None:
        return list(reasons)

    return [
        reason.model_copy(
            update={"inputs": resolve_variable_select_input_options(reason.inputs, variable_pool=variable_pool)}
        )
        if isinstance(reason, HumanInputRequired)
        else reason
        for reason in reasons
    ]


def apply_dify_debug_email_recipient(
    method: DeliveryChannelConfig,
    *,
    enabled: bool,
    actor_id: str | None,
) -> DeliveryChannelConfig:
    """Apply the Dify debugger-specific email recipient override outside `graphon`."""
    if not enabled:
        return method
    if not isinstance(method, EmailDeliveryMethod):
        return method
    if not method.config.debug_mode:
        return method

    if actor_id is None:
        debug_recipients = EmailRecipients(include_bound_group=False, items=[])
    else:
        debug_recipients = EmailRecipients(
            include_bound_group=False,
            items=[BoundRecipient(reference_id=actor_id)],
        )
    debug_config = method.config.with_recipients(debug_recipients)
    return method.model_copy(update={"config": debug_config})
