"""Short-lived socket presence and per-publication capabilities across API workers."""

import hashlib
import secrets
import time
from typing import Any

from socketio.exceptions import TimeoutError as SocketTimeout

from extensions.ext_redis import RedisClientWrapper
from services.desktop import Device, Publication


def grant_key(token: str) -> str:
    """Return a Redis key without including the raw bearer."""
    return "desktop:grant:" + hashlib.sha256(token.encode()).hexdigest()


class SocketChannel:
    def __init__(self, redis: RedisClientWrapper, socket: Any, workspace: str) -> None:
        """Bind one deployment workspace. Registration itself grants no execution rights."""
        self.redis = redis
        self.socket = socket
        self.key = f"desktop:{workspace}:online"

    def register(self, device: Device) -> None:
        """Refresh a validated socket's 45-second presence and discard expired leases."""
        now = time.time()
        self.redis.setex(f"{self.key}:{device.id}", 45, device.model_dump_json())
        self.redis.zadd(self.key, {device.id: now + 45})
        self.redis.zremrangebyscore(self.key, "-inf", now)

    def disconnect(self, sid: str) -> None:
        """Remove only this socket's lease and index entry."""
        self.redis.zrem(self.key, sid)
        self.redis.delete(f"{self.key}:{sid}")

    def online(self) -> list[Device]:
        """Read indexed leases, dropping those that expired while reading."""
        entries = self.redis.zrangebyscore_withscores(self.key, str(time.time()), "+inf")
        return [
            Device.model_validate_json(raw)
            for sid, _ in entries
            if (raw := self.redis.get(f"{self.key}:{sid.decode()}"))
        ]

    def deliver(self, sid: str, publication: Publication, snapshot: dict[str, Any]) -> None:
        """Send to one socket. Revoke the new grant on failed delivery or missing acknowledgement."""
        token = secrets.token_urlsafe(32)
        key = grant_key(token)
        self.redis.setex(key, 86400, publication.model_dump_json())
        try:
            saved = self.socket.call("snapshot", {**snapshot, "token": token}, to=sid, namespace="/desktop", timeout=8)
            if saved is not True:
                raise ValueError("Desktop could not save the app")
        except SocketTimeout as error:
            self.redis.delete(key)
            raise ValueError("Desktop did not acknowledge delivery") from error
        except Exception:
            self.redis.delete(key)
            raise

    def resolve(self, token: str) -> Publication:
        """Load an unexpired grant or fail before workflow lookup."""
        raw = self.redis.get(grant_key(token))
        if not raw:
            raise PermissionError
        return Publication.model_validate_json(raw)
