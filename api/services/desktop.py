"""Desktop demo. A socket can receive a publication only by explicit Studio dispatch."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import BaseModel, Field, JsonValue


class Device(BaseModel):
    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")
    name: str = Field(min_length=1, max_length=80)


class Publication(BaseModel):
    workspace: str
    account: str
    app: str
    workflow: str


class Invocation(BaseModel):
    node_id: str = Field(min_length=1, max_length=128)
    inputs: dict[str, JsonValue]
    messages: list[str]


class DesktopChannel(Protocol):
    """Leases are scoped to the configured workspace. Only the server issues socket IDs and grants."""

    def register(self, device: Device) -> None: ...
    def disconnect(self, sid: str) -> None: ...
    def online(self) -> list[Device]: ...
    def deliver(self, sid: str, publication: Publication, snapshot: dict[str, Any]) -> None: ...
    def resolve(self, token: str) -> Publication: ...


@dataclass(frozen=True)
class DesktopService:
    workspace: str
    channel: DesktopChannel
    snapshot: Callable[[str, str], dict[str, Any]]
    execute: Callable[[Publication, Invocation], dict[str, Any]]

    def register(self, device: Device) -> bool:
        """Refresh the socket lease only for an enabled deployment. Return admission status."""
        if not self.workspace:
            return False
        self.channel.register(device)
        return True

    def online(self, workspace: str) -> list[Device]:
        """Return live receivers only to the configured workspace."""
        return self.channel.online() if self.workspace and self.workspace == workspace else []

    def send(self, workspace: str, account: str, app: str, sid: str) -> None:
        """After Studio admission, deliver the selected publication to one live socket or fail."""
        if not any(device.id == sid for device in self.online(workspace)):
            raise ValueError("Desktop is offline")
        snapshot = self.snapshot(workspace, app)
        publication = Publication(workspace=workspace, account=account, app=app, workflow=snapshot["workflow_id"])
        self.channel.deliver(sid, publication, snapshot)

    def run(self, token: str, invocation: Invocation) -> dict[str, Any]:
        """Resolve an issued grant. Missing, expired or wrong-workspace grants never reach execution."""
        if not self.workspace or not token:
            raise PermissionError
        publication = self.channel.resolve(token)
        if publication.workspace != self.workspace:
            raise PermissionError
        return self.execute(publication, invocation)
