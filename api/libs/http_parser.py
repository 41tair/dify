import re
from io import BytesIO

from flask import Request
from werkzeug.datastructures import Headers


def serialize_request(request: Request) -> bytes:
    method = request.method
    # ``Request.full_path`` always appends a "?" separator, even when the query
    # string is empty. Strip only that separator; a trailing "?" that belongs to
    # the query string itself is data and must be preserved for downstream
    # consumers of the serialized request.
    path = request.full_path
    if not request.query_string and path.endswith("?"):
        path = path[:-1]
    raw = f"{method} {path} HTTP/1.1\r\n".encode()

    for name, value in request.headers.items():
        raw += f"{name}: {value}\r\n".encode()

    raw += b"\r\n"

    body = request.get_data(as_text=False)
    if body:
        raw += body

    return raw


def _split_http(raw_data: bytes) -> tuple[list[bytes], bytes]:
    """Split at the first LF or CRLF blank line without interpreting any bytes in the body."""
    separator = re.search(rb"\r\n\r\n|\n\n", raw_data)
    headers, body = (raw_data[: separator.start()], raw_data[separator.end() :]) if separator else (raw_data, b"")
    return re.split(rb"\r?\n", headers), body


def deserialize_request(raw_data: bytes) -> Request:
    """Reconstruct a stored request from the first header block and its unmodified payload."""
    lines, body = _split_http(raw_data)

    if not lines or not lines[0]:
        raise ValueError("Empty HTTP request")

    request_line = lines[0].decode("utf-8", errors="ignore")
    parts = request_line.split(" ", 2)
    if len(parts) < 2:
        raise ValueError(f"Invalid request line: {request_line}")

    method = parts[0]
    full_path = parts[1]
    protocol = parts[2] if len(parts) > 2 else "HTTP/1.1"

    if "?" in full_path:
        path, query_string = full_path.split("?", 1)
    else:
        path = full_path
        query_string = ""

    headers = Headers()
    for line in lines[1:]:
        if not line:
            continue
        line_str = line.decode("utf-8", errors="ignore")
        if ":" not in line_str:
            continue
        name, value = line_str.split(":", 1)
        headers.add(name, value.strip())

    host = headers.get("Host", "localhost")
    if ":" in host:
        server_name, server_port = host.rsplit(":", 1)
    else:
        server_name = host
        server_port = "80"

    environ = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": query_string,
        "SERVER_NAME": server_name,
        "SERVER_PORT": server_port,
        "SERVER_PROTOCOL": protocol,
        "wsgi.input": BytesIO(body),
        "wsgi.url_scheme": "http",
    }

    if "Content-Type" in headers:
        content_type = headers.get("Content-Type")
        if content_type is not None:
            environ["CONTENT_TYPE"] = content_type

    if "Content-Length" in headers:
        content_length = headers.get("Content-Length")
        if content_length is not None:
            environ["CONTENT_LENGTH"] = content_length
    elif body:
        environ["CONTENT_LENGTH"] = str(len(body))

    for name, value in headers.items():
        if name.upper() in ("CONTENT-TYPE", "CONTENT-LENGTH"):
            continue
        env_name = f"HTTP_{name.upper().replace('-', '_')}"
        environ[env_name] = value

    return Request(environ)


def deserialize_response(raw_data: bytes) -> tuple[int, tuple[tuple[str, str], ...], bytes]:
    """Parse a raw HTTP response without injecting headers or decoding the body.

    Accept CRLF and LF framing, rejecting empty input, invalid status lines and
    invalid header values before a caller can act on the response.
    """
    lines, body = _split_http(raw_data)

    if not lines or not lines[0]:
        raise ValueError("Empty HTTP response")

    status = re.fullmatch(rb"HTTP/[0-9]+(?:\.[0-9]+)? ([1-5][0-9]{2})(?: .*)?", lines[0])
    if status is None:
        raise ValueError("Invalid status line")
    status_code = int(status[1])

    headers = Headers()
    for line in lines[1:]:
        name, separator, value = line.decode("utf-8", errors="ignore").partition(":")
        if separator:
            headers.add(name, value.strip())

    return status_code, tuple(headers.items()), body
