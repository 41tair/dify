"""Closeable generation streams with a single owner for each concurrency slot."""

from collections.abc import Iterator
from typing import Protocol


class SlotRelease(Protocol):
    def exit(self, request_id: str) -> None: ...


class RateLimitGenerator:
    def __init__(self, rate_limit: SlotRelease, generator: Iterator[str], request_id: str) -> None:
        """Take ownership of an admitted slot and the underlying stream until close or exhaustion."""
        self.rate_limit = rate_limit
        self.generator = generator
        self.request_id = request_id
        self.closed = False

    def __iter__(self) -> Iterator[str]:
        return self

    def __next__(self) -> str:
        if self.closed:
            raise StopIteration
        try:
            return next(self.generator)
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        """Release the slot once and close the source even if the release fails."""
        if not self.closed:
            self.closed = True
            try:
                self.rate_limit.exit(self.request_id)
            finally:
                if hasattr(self.generator, "close"):
                    self.generator.close()
