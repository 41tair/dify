"""Scoped MCP provider data for Console and OpenAPI tests."""

import hashlib
import json

from sqlalchemy.orm import Session, sessionmaker

from core.helper import encrypter
from machinery.context import RequestContext
from models.tools import MCPToolProvider

PROVIDER_ID = "0b2bd1e4-3a7d-4a0b-9f2a-9b2d6f3c1e55"
TENANT_ID = "3f0a1c4e-1f3d-4a4e-9a1f-2a6f8c5d0b11"
USER_ID = "00000000-0000-4000-8000-000000000010"
SERVER_URL = "https://mcp.example.com/sse"


CONTEXT = RequestContext(request_id="test", trace_id=None, account_id=USER_ID, active_workspace_id=TENANT_ID)


def persist_provider(
    sqlite_session_factory: sessionmaker[Session],
    *,
    provider_id: str = PROVIDER_ID,
    name: str = "Docs MCP",
    server_identifier: str = "docs_mcp",
    server_url: str = SERVER_URL,
    authed: bool = False,
    credentials: dict[str, str] | None = None,
) -> MCPToolProvider:
    encrypted_credentials = (
        json.dumps({key: encrypter.encrypt_token(TENANT_ID, value) for key, value in credentials.items()})
        if credentials is not None
        else None
    )
    provider = MCPToolProvider(
        name=name,
        server_identifier=server_identifier,
        server_url=encrypter.encrypt_token(TENANT_ID, server_url),
        server_url_hash=hashlib.sha256(server_url.encode()).hexdigest(),
        icon="icon",
        tenant_id=TENANT_ID,
        user_id=USER_ID,
        authed=authed,
        encrypted_credentials=encrypted_credentials,
    )
    provider.id = provider_id
    with sqlite_session_factory.begin() as session:
        session.add(provider)
    return provider
