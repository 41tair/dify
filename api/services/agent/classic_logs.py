"""Present historical Classic Agent iterations after the owner-scoped read has finished."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from libs.datetime_utils import ensure_aware_utc
from machinery.context import AppRequestContext, RequestContext
from services.agent.classic_log_contracts import ClassicAgentLog, ClassicLogResult, LoggedToolCall
from services.errors.app import ConsoleAppNotFoundError


class ClassicLogReader(Protocol):
    def read_classic_log(
        self, app: AppRequestContext, *, account_id: str, conversation_id: str, message_id: str
    ) -> ClassicAgentLog:
        """Read the conversation and message under the admitted App and release all rows or raise ValueError."""
        ...


class ClassicLogTools(Protocol):
    def configured_tools(self, config: Mapping[str, object]) -> Mapping[str, tuple[str, str]]:
        """Return the first configured provider per tool name or raise ValueError for a missing Agent config."""
        ...

    def icon(self, tenant_id: str, provider_type: str, provider_id: str) -> object:
        """Look up a tool icon under the admitted workspace, allowing an empty result."""
        ...


@dataclass(frozen=True, slots=True)
class ClassicAgentLogs:
    reader: ClassicLogReader
    tools: ClassicLogTools

    def get(
        self, context: RequestContext, app: AppRequestContext, *, conversation_id: str, message_id: str
    ) -> ClassicLogResult:
        """Read one admitted message and render it in the caller's timezone without retaining a transaction.

        Historical calls retain their original order, payloads and failures, including repeated tool names.
        """
        if app.tenant_id != context.active_workspace_id:
            raise ConsoleAppNotFoundError("App not found.")
        log = self.reader.read_classic_log(
            app, account_id=context.account_id, conversation_id=conversation_id, message_id=message_id
        )
        start_time = ensure_aware_utc(log.created_at).astimezone(ZoneInfo(log.timezone)).isoformat()
        configured = self.tools.configured_tools(log.config)
        return {
            "meta": {
                "status": "success",
                "executor": log.executor or "Unknown",
                "start_time": start_time,
                "elapsed_time": log.elapsed_time,
                "total_tokens": log.answer_tokens + log.message_tokens,
                "agent_mode": log.agent_mode,
                "iterations": len(log.iterations),
            },
            "iterations": [
                {
                    "tokens": item.tokens,
                    "tool_calls": [self._call(app.tenant_id, call, configured) for call in item.calls],
                    "tool_raw": {"inputs": item.inputs, "outputs": item.observation},
                    "thought": item.thought,
                    "created_at": item.created_at.isoformat(),
                    "files": item.files,
                }
                for item in log.iterations
            ],
            "files": log.files,
        }

    def _call(self, tenant_id: str, call: LoggedToolCall, configured: Mapping[str, tuple[str, str]]) -> dict[str, Any]:
        """Prefer stored provider metadata and preserve the configured fallback for older calls."""
        meta = call.meta
        tool_config = meta.get("tool_config")
        if not isinstance(tool_config, dict):
            tool_config = {}
        provider_type = tool_config.get("tool_provider_type", "")
        provider_id = tool_config.get("tool_provider", "")
        fallback = configured.get(call.name)
        if not provider_type and fallback:
            provider_type = fallback[0]
            provider_id = provider_id or fallback[1]

        icon: object = ""
        if provider_type and provider_type != "dataset-retrieval":
            icon = self.tools.icon(tenant_id, provider_type, provider_id)
            if not icon and fallback:
                icon = self.tools.icon(tenant_id, *fallback)

        return {
            "status": "success" if not meta.get("error") else "error",
            "error": meta.get("error"),
            "time_cost": meta.get("time_cost", 0),
            "tool_name": call.name,
            "tool_label": call.label,
            "tool_input": call.inputs,
            "tool_output": call.output,
            "tool_parameters": meta.get("tool_parameters", {}),
            "tool_icon": icon,
        }
