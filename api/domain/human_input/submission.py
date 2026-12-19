"""Validate v1 action and required fields after tenant-specific input reconstruction."""

from collections.abc import Mapping, Sequence
from typing import Any, Protocol


class FormInput(Protocol):
    @property
    def output_variable_name(self) -> str: ...


class UserAction(Protocol):
    @property
    def id(self) -> str: ...


class HumanInputSubmissionValidationError(ValueError):
    pass


def validate_human_input_submission(
    *,
    inputs: Sequence[FormInput],
    user_actions: Sequence[UserAction],
    selected_action_id: str,
    form_data: Mapping[str, Any],
) -> None:
    """Reject unknown actions before reporting absent inputs in definition order."""
    available_actions = {action.id for action in user_actions}
    if selected_action_id not in available_actions:
        msg = f"Invalid action: {selected_action_id}"
        raise HumanInputSubmissionValidationError(msg)

    provided_inputs = set(form_data.keys())
    missing_inputs = [
        form_input.output_variable_name
        for form_input in inputs
        if form_input.output_variable_name not in provided_inputs
    ]

    if missing_inputs:
        missing_list = ", ".join(missing_inputs)
        msg = f"Missing required inputs: {missing_list}"
        raise HumanInputSubmissionValidationError(msg)
