"""Encode browser callbacks for the plugin daemon's raw HTTP contract."""

from werkzeug.wrappers import Request


def serialize_oauth_callback(request: Request) -> bytes:
    """Preserve the full path (including a trailing question mark), headers in order and exact body."""
    protocol = request.headers.get("HTTP_VERSION", "HTTP/1.1")
    line = f"{request.method} {request.full_path} {protocol}\r\n".encode()
    headers = b"".join(f"{name}: {value}\r\n".encode() for name, value in request.headers.items())
    return line + headers + b"\r\n" + request.get_data(as_text=False)
