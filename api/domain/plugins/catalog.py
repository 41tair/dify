"""Pure decisions for the workspace plugin catalog."""

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum, auto


class PluginCategory(StrEnum):
    Tool = auto()
    Model = auto()
    Extension = auto()
    AgentStrategy = "agent-strategy"
    Datasource = "datasource"
    Trigger = "trigger"


@dataclass(frozen=True, slots=True)
class CategoryFilter:
    query: str
    tags: Sequence[str]
    language: str

    def complete_models(self, category: str, page: int, has_more: bool) -> bool:
        """Only a complete, unfiltered first model page may replace the remote provider marker."""
        return category == "model" and page == 1 and not has_more and not self.query and not self.tags

    def matches(self, name: str, label: str, description: str, labels: Sequence[str]) -> bool:
        """Match any requested tag and search the already localized provider text."""
        query = self.query.lower()
        return (not self.tags or any(tag in labels for tag in self.tags)) and (
            not query or any(query in value.lower() for value in (name, label, description))
        )


def endpoint_count(value: object) -> int:
    """Treat the daemon's negative sentinel and malformed counters as zero."""
    if isinstance(value, int | str):
        try:
            return max(0, int(value))
        except ValueError:
            return 0
    return 0
