"""Detached pagination shared by account and workspace token management."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class TokenPage[T]:
    """Page boundaries count credentials even when a credential expands into multiple binding rows."""

    data: tuple[T, ...]
    page: int
    limit: int
    total: int

    @property
    def has_more(self) -> bool:
        """For the validated one-based page, report whether another credential remains."""
        return self.page * self.limit < self.total
