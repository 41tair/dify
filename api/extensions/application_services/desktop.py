"""Composition for the optional single-workspace desktop demo."""

from sqlalchemy.orm import Session, sessionmaker

from adapters.desktop_channel import SocketChannel
from adapters.desktop_workflow import DesktopWorkflow
from configs import dify_config
from extensions.ext_redis import redis_client
from extensions.ext_socketio import sio
from services.desktop import DesktopService
from services.knowledge.retrieval.retrieval import KnowledgeRetriever


def build_desktop_service(database: sessionmaker[Session], retrieval: KnowledgeRetriever) -> DesktopService:
    """Bind the configured workspace to existing socket, Redis and node runtimes without I/O."""
    workspace = dify_config.DESKTOP_WORKSPACE_ID
    runtime = DesktopWorkflow(database, retrieval)
    return DesktopService(workspace, SocketChannel(redis_client, sio, workspace), runtime.snapshot, runtime.execute)
