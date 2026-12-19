"""Resource access token vocabulary shared by persistence and application services."""

from enum import StrEnum

TOKEN_PREFIX = "sk-"
VISIBLE_PREFIX_LENGTH = 8
VISIBLE_SUFFIX_LENGTH = 4


class ResourceAccessTokenResourceType(StrEnum):
    APP = "app"
    KNOWLEDGE = "knowledge"
