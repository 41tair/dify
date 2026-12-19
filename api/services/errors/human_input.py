"""Application-visible conflicts for human-input form handling."""

from domain.human_input.enums import HumanInputFormStatus


class FormAlreadyHandledError(Exception):
    def __init__(self, status: HumanInputFormStatus):
        self.status = status
        super().__init__(f"Form is no longer waiting: {status}")
