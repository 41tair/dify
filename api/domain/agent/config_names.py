"""Single path segments and Skill names accepted by Agent configuration assets."""

import re
from typing import Final

_CONFIG_SKILL_NAME_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def validate_config_name(name: str) -> str:
    """Trim one asset name and reject blank, reserved, multi-segment or control-character paths."""
    normalized = name.strip()
    if not normalized:
        raise ValueError("config asset name must not be blank")
    if normalized in {".", ".."}:
        raise ValueError("config asset name must not be '.' or '..'")
    if "/" in normalized or "\\" in normalized:
        raise ValueError("config asset name must be a single path segment")
    if "\x00" in normalized or any(ord(ch) < 0x20 for ch in normalized):
        raise ValueError("config asset name must not contain control characters")
    return normalized


def validate_config_skill_name(name: str) -> str:
    """Return a normalized asset name only when it also matches the Skill identifier pattern."""
    normalized = validate_config_name(name)
    if _CONFIG_SKILL_NAME_PATTERN.fullmatch(normalized) is None:
        raise ValueError(f"config skill name {normalized!r} must match {_CONFIG_SKILL_NAME_PATTERN.pattern}")
    return normalized
