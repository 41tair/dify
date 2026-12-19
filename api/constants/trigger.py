from typing import Final

from enums.invocation import AppTriggerType

TRIGGER_WEBHOOK_NODE_TYPE: Final[str] = AppTriggerType.TRIGGER_WEBHOOK.value
TRIGGER_SCHEDULE_NODE_TYPE: Final[str] = AppTriggerType.TRIGGER_SCHEDULE.value
TRIGGER_PLUGIN_NODE_TYPE: Final[str] = AppTriggerType.TRIGGER_PLUGIN.value

TRIGGER_NODE_TYPES: Final[frozenset[str]] = frozenset(
    (
        TRIGGER_WEBHOOK_NODE_TYPE,
        TRIGGER_SCHEDULE_NODE_TYPE,
        TRIGGER_PLUGIN_NODE_TYPE,
    )
)


def is_trigger_node_type(node_type: str) -> bool:
    return node_type in TRIGGER_NODE_TYPES


def default_schedule_config() -> dict[str, object]:
    """Return a fresh schedule for new nodes and for exports stripped of workspace settings."""
    return {
        "mode": "visual",
        "frequency": "daily",
        "visual_config": {"time": "12:00 AM", "on_minute": 0, "weekdays": ["sun"], "monthly_days": [1]},
        "timezone": "UTC",
    }
