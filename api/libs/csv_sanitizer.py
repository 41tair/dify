"""Keep spreadsheet applications from interpreting exported values as formulas."""


class CSVSanitizer:
    """Share the same formula prefixes for streamed CSV rows and archived spreadsheet exports."""

    FORMULA_CHARS = frozenset(("=", "+", "-", "@", "\t", "\r"))

    @classmethod
    def sanitize_value(cls, value: object) -> str:
        """Render null as an empty cell and prefix a leading formula character with one quote."""
        text = "" if value is None else str(value)
        return f"'{text}" if text and text[0] in cls.FORMULA_CHARS else text
