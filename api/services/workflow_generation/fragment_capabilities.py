"""Request-local capability discovery. Only public snapshot records are cached across tenants."""

import re
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

import orjson

from core.workflow.generator.tool_catalogue import ToolCatalogueEntry
from services.trigger.api_entities import TriggerProviderApiEntity

FILES = Path(__file__).with_name("fragment_files")
type Record = dict[str, Any]


@dataclass(frozen=True)
class Workspace:
    """Only the caller's effective IM binding may supply a recipient. Empty means setup is required."""

    tools: list[ToolCatalogueEntry] = field(default_factory=list)
    triggers: list[TriggerProviderApiEntity] = field(default_factory=list)
    im_provider: str = ""
    contact_id: str = ""


# The snapshot omits event outputs. Project only known fields from the official
# triggers/{gmail_trigger,outlook_trigger}/events declarations. Installed schemas win.
_MAIL_OUTPUTS = {
    "langgenius/gmail_trigger/gmail_trigger:gmail_message_added": {"messages": "array"},
    "langgenius/outlook_trigger/outlook_trigger:email_received": {
        "sender": "object",
        "subject": "string",
        "bodyPreview": "string",
    },
}


def _terms(text: str) -> set[str]:
    """Split identifiers and natural language into comparable words and Chinese bigrams."""
    words = set(re.findall(r"[a-z0-9]{2,}", text.casefold()))
    for phrase in re.findall(r"[\u4e00-\u9fff]+", text):
        words.update(phrase[i : i + 2] for i in range(len(phrase) - 1))
    return words


def _entry(provider: str, name: str, kind: str, description: str, **metadata: Any) -> Record:
    """Index a public declaration by provider and operation, keeping routing terms out of prompts."""
    key = f"{provider}:{name}"
    return {
        "key": key,
        "provider_id": provider,
        "name": name,
        "kind": kind,
        "description": description[:300],
        "terms": _terms(description[:300]),
        "provider_terms": _terms(provider),
        "name_terms": _terms(name),
        **metadata,
    }


@cache
def snapshot() -> tuple[Record, Record]:
    """Read the demo snapshot once. Return separate legacy bindings and searchable declarations."""
    source = orjson.loads((FILES / "plugins.json").read_bytes())
    indexed = {}
    for plugin_id, plugin in source.pop("_marketplace")["plugins"].items():
        provider = plugin.get("provider_id")
        if provider and plugin["category"] in ("tool", "trigger"):
            kind = "event" if plugin["category"] == "trigger" else "action"
            for item in plugin.get("events" if kind == "event" else "tools", []):
                description = item.get("description") or item.get("label") or {}
                key = f"{provider}:{item['name']}"
                schema = item.get("output_schema") or {}
                if key in _MAIL_OUTPUTS:
                    schema = {"type": "object", "properties": {k: {"type": v} for k, v in _MAIL_OUTPUTS[key].items()}}
                indexed[key] = _entry(
                    provider,
                    item["name"],
                    kind,
                    " ".join(description.get(k) or "" for k in ("en_US", "zh_Hans")),
                    plugin_id=plugin_id,
                    plugin_unique_identifier=plugin.get("plugin_unique_identifier", ""),
                    tool_label=(item.get("label") or {}).get("en_US") or item["name"],
                    parameters=item.get("parameters", []),
                    output_schema=schema,
                    installed=False,
                )
    return source, indexed


def discover(instruction: str, workspace: Workspace) -> Record:
    """Rank tools and events separately, preferring matching installed declarations over snapshot versions."""
    legacy, marketplace = snapshot()
    entries = marketplace.copy()
    for tool in workspace.tools:
        if tool["provider_type"] == "builtin":
            item = _entry(
                tool["provider_name"],
                tool["tool_name"],
                "action",
                tool["description"],
                plugin_id=tool["plugin_id"],
                plugin_unique_identifier=tool.get("plugin_unique_identifier", ""),
                tool_label=tool["tool_label"],
                parameters=tool.get("parameters", []),
                output_schema=tool.get("output_schema", {}),
                installed=True,
            )
            entries[item["key"]] = item
    for plugin in workspace.triggers:
        if plugin.plugin_id and plugin.plugin_unique_identifier:
            provider = plugin.name if "/" in plugin.name else f"{plugin.plugin_id}/{plugin.name}"
            for event in plugin.events:
                item = _entry(
                    provider,
                    event.name,
                    "event",
                    event.description.en_US,
                    plugin_id=plugin.plugin_id,
                    plugin_unique_identifier=plugin.plugin_unique_identifier,
                    tool_label=event.identity.label.en_US,
                    parameters=[p.model_dump(mode="json") for p in event.parameters],
                    output_schema=dict(event.output_schema or {}),
                    installed=True,
                )
                entries[item["key"]] = item

    terms = _terms(instruction)
    if terms & {"邮件", "邮箱", "email", "mail", "emails"}:
        terms.update(("gmail", "outlook", "received", "incoming"))
    if terms & {"发送", "通知", "消息", "notify", "post"}:
        terms.update(("send", "message"))
    if "钉钉" in terms:
        terms.add("dingtalk")

    def score(entry: Record) -> int:
        """Reward named providers and operations more than incidental description matches."""
        return (
            10 * len(terms & entry["provider_terms"])
            + 4 * len(terms & entry["name_terms"])
            + len(terms & entry["terms"])
        )

    selected = legacy.copy()
    ranked = sorted(
        ((score(entry), entry) for entry in entries.values()),
        key=lambda pair: (pair[0], pair[1]["installed"], pair[1]["provider_id"].startswith("langgenius/")),
        reverse=True,
    )
    counts: dict[tuple[str, str], int] = {}
    for relevance, entry in ranked:
        bucket = entry["kind"], entry["provider_id"]
        if relevance and counts.get(bucket, 0) < 4 and counts.get((entry["kind"], "*"), 0) < 16:
            counts[bucket] = counts.get(bucket, 0) + 1
            total = entry["kind"], "*"
            counts[total] = counts.get(total, 0) + 1
            selected[entry["key"]] = entry
    return selected
