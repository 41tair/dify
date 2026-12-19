from dataclasses import dataclass

from clients.mcp.session.base_session import BaseSession
from runtime_contracts.mcp.types import (
    LATEST_PROTOCOL_VERSION,
    RequestId,
    RequestParams,
)

# 2025-06-18 stays explicit: it is no longer LATEST_PROTOCOL_VERSION, but servers still negotiate down to it.
SUPPORTED_PROTOCOL_VERSIONS: list[str] = ["2024-11-05", "2025-03-26", "2025-06-18", LATEST_PROTOCOL_VERSION]


@dataclass
class RequestContext[SessionT: BaseSession, LifespanContextT]:
    request_id: RequestId
    meta: RequestParams.Meta | None
    session: SessionT
    lifespan_context: LifespanContextT
