"""End-user history includes runtime agents. Only the original chat modes expose variables."""

from enums.invocation import AppMode


def supports_conversation_variables(mode: str) -> bool:
    """Return whether an admitted mode exposes workflow-backed conversation variables."""
    return mode in {AppMode.CHAT, AppMode.AGENT_CHAT, AppMode.ADVANCED_CHAT}


def supports_conversation_history(mode: str) -> bool:
    """Allow history and suggestions for the three chat modes and the distinct agent runtime."""
    return mode == AppMode.AGENT or supports_conversation_variables(mode)


def supports_completion_messages(mode: str) -> bool:
    """Only completion applications support saved messages and more-like-this generation."""
    return mode == AppMode.COMPLETION
