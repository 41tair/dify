from enum import StrEnum, auto


class AgentConfigDraftType(StrEnum):
    """Editable Agent Soul draft workspace type."""

    # Shared Agent Console draft edited by users before publishing.
    DRAFT = "draft"
    # Per-editor build draft mutated during debug/build mode.
    DEBUG_BUILD = "debug_build"


class PlanningStrategy(StrEnum):
    ROUTER = auto()
    REACT_ROUTER = auto()
    REACT = auto()
    FUNCTION_CALL = auto()
