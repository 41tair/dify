"""Increment numeric suffixes for names within a caller-selected owner scope."""

import re
from collections.abc import Sequence


def generate_incremental_name(
    names: Sequence[str],
    default_pattern: str,
) -> str:
    """Return the next suffix for an exact literal prefix, starting at one when no existing name matches."""
    pattern = rf"^{re.escape(default_pattern)}\s+(\d+)$"
    numbers = []

    strip_name = str.rstrip if default_pattern[:1].isspace() else str.strip
    for name in filter(None, names):
        match = re.match(pattern, strip_name(name))
        if match:
            numbers.append(int(match.group(1)))

    if not numbers:
        return f"{default_pattern} 1"

    max_number = max(numbers)
    return f"{default_pattern} {max_number + 1}"
