"""Keep spreadsheet applications from interpreting exported values as formulas."""

import re


class CSVSanitizer:
    """Share the same formula prefixes for streamed CSV rows and archived spreadsheet exports."""

    # Keep this pattern compatible with both Python and the Arrow CSV archive writer.
    FORMULA_PREFIX = re.compile(r"^(?:[\t\r]|[ \t\r\n]*[=+@-])")

    @classmethod
    def sanitize_value(cls, value: object) -> str:
        """Render null as an empty cell and quote formula prefixes even after leading whitespace."""
        text = "" if value is None else str(value)
        return f"'{text}" if cls.FORMULA_PREFIX.match(text) else text
