from enum import StrEnum


class TagType(StrEnum):
    """Tag type"""

    KNOWLEDGE = "knowledge"
    APP = "app"
    AGENT = "agent"
    SNIPPET = "snippet"
    SKILL = "skill"
