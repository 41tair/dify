"""Translate scoped MCP tool calls to the existing app generation runtime."""

import json
import logging
from collections.abc import Generator, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from core.app.features.rate_limiting.rate_limit import RateLimitGenerator
from enums.app import AppMode
from repositories.app.mcp_server_repository import require_active_binding
from repositories.app_scoped_end_user_repository import require_mcp_user
from runtime_contracts.generation import InvokeFrom
from services.app.mcp_runtime import (
    ForwardedIdentityError,
    InvalidToolCallError,
    MCPIdentity,
    ServerUnavailableError,
    ToolAnswer,
    ToolArgumentsDict,
    ToolExecutionError,
)
from services.app_generate_service import AppGenerateService
from services.enterprise.base import MCPTokenError
from services.enterprise.enterprise_service import EnterpriseService
from services.errors.app import TriggerWorkflowServiceModeUnavailableError

logger = logging.getLogger(__name__)


def verify_identity(token: str, app_id: str) -> str:
    """Verify a forwarded credential against the target app outside any database transaction."""
    try:
        return EnterpriseService.verify_mcp_identity_token(token, app_id)
    except MCPTokenError as error:
        raise ForwardedIdentityError(f"Forwarded identity rejected: {error}") from error


@contextmanager
def _tool_errors() -> Generator[None]:
    """Map only errors from app generation and decoding. Preserve the dedicated workflow refusal."""
    try:
        yield
    except TriggerWorkflowServiceModeUnavailableError:
        raise
    except ValueError as error:
        raise InvalidToolCallError(str(error)) from error
    except Exception as error:
        raise ToolExecutionError(str(error)) from error


@dataclass(frozen=True, slots=True)
class MCPGeneration:
    sessions: sessionmaker[Session]
    generation: AppGenerateService

    def generate(self, identity: MCPIdentity, user_id: str, mode: AppMode, args: ToolArgumentsDict) -> ToolAnswer:
        """Reattach scoped records, end the read before generation and commit before consuming a stream.

        Generation owns intermediate commits, so a transaction context cannot span the generate call.
        """
        with self.sessions(expire_on_commit=False) as session:
            _, app = require_active_binding(session, identity)
            if app.mode != mode:
                raise ServerUnavailableError
            user = require_mcp_user(session, identity, user_id)
            session.commit()
            with _tool_errors():
                response = self.generation.generate(
                    session=session,
                    app_model=app,
                    user=user,
                    args=args,
                    invoke_from=InvokeFrom.SERVICE_API,
                    streaming=mode == AppMode.AGENT_CHAT,
                )
            session.commit()
        with _tool_errors():
            answer = extract_answer_from_response(mode, response)
            return ToolAnswer(answer, extract_structured_output(mode, response, answer))


def extract_structured_output(mode: AppMode, response: Any, answer: str) -> dict[str, Any] | None:
    """Build MCP structured tool output (2025-06-18) from the app response.

    WORKFLOW mode exposes the raw outputs mapping; chat/agent/completion modes expose the
    answer string under an "answer" key. Returns None when no structured output is available.
    """
    match mode:
        case AppMode.WORKFLOW:
            if isinstance(response, Mapping):
                data = response.get("data")
                if isinstance(data, Mapping):
                    outputs = data.get("outputs")
                    # All three guards use Mapping for consistency; coerce to a concrete dict
                    # because structuredContent must be a JSON object (dict[str, Any]).
                    if isinstance(outputs, Mapping):
                        return dict(outputs)
            return None
        case AppMode.ADVANCED_CHAT | AppMode.CHAT | AppMode.AGENT_CHAT | AppMode.COMPLETION:
            return {"answer": answer}
        case _:
            return None


def extract_answer_from_response(mode: AppMode, response: Any) -> str:
    """Extract answer from app generate response"""
    answer = ""

    match response:
        case RateLimitGenerator():
            answer = process_streaming_response(response)
        case Mapping():
            answer = process_mapping_response(mode, response)
        case _:
            logger.warning("Unexpected response type: %s", type(response))

    return answer


def process_streaming_response(response: RateLimitGenerator) -> str:
    """Collect agent deltas and release the admitted slot on completion or decoding failure."""
    answer = ""
    with closing(response):
        for item in response:
            if isinstance(item, str) and item.startswith("data: "):
                try:
                    json_str = item[6:].strip()
                    parsed_data = json.loads(json_str)
                    if parsed_data.get("event") == "agent_message":
                        answer += parsed_data.get("answer", "")
                except json.JSONDecodeError:
                    pass
    return answer


def process_mapping_response(mode: AppMode, response: Mapping) -> str:
    """Process mapping response based on app mode"""
    match mode:
        case AppMode.ADVANCED_CHAT | AppMode.COMPLETION | AppMode.CHAT | AppMode.AGENT_CHAT:
            return response.get("answer", "")
        case AppMode.WORKFLOW:
            return json.dumps(response["data"]["outputs"], ensure_ascii=False)
        case _:
            raise ValueError("Invalid app mode: " + str(mode))
