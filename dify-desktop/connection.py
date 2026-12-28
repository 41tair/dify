"""A background Socket.IO receiver. Delivery can only update the library."""

import socket
import threading

import socketio


class Receiver(threading.Thread):
    def __init__(self, server, library, notify):
        super().__init__(daemon=True)
        self.server = server
        self.library = library
        self.notify = notify
        self.stop = threading.Event()

    def run(self):
        identity = {"name": socket.gethostname()[:80]}
        client = socketio.Client(reconnection=False, request_timeout=5)

        @client.on("snapshot", namespace="/desktop")
        def receive(snapshot):
            if self.stop.is_set():
                return False
            try:
                self.library.receive(self.server, snapshot)
            except (ValueError, TypeError, KeyError, OSError):
                return False
            self.notify(self.server, "已连接 · 已接收应用")
            return True

        while not self.stop.is_set():
            try:
                client.connect(
                    self.server,
                    auth=identity,
                    namespaces=["/desktop"],
                    transports=["websocket"],
                    wait_timeout=6,
                )
                self.notify(self.server, "已连接")
                while client.connected and not self.stop.wait(1):
                    if not client.call(
                        "heartbeat", identity, namespace="/desktop", timeout=6
                    ):
                        raise ConnectionError("注册失败")
                    self.stop.wait(12)
            except (socketio.exceptions.SocketIOError, OSError, ValueError) as exc:
                self.notify(self.server, f"连接失败 · {str(exc)[:75]}")
            finally:
                client.disconnect()
            if not self.stop.is_set():
                self.notify(self.server, "未连接 · 正在重试，请检查地址及工作区配置")
                self.stop.wait(4)
