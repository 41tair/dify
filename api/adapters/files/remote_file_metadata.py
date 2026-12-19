import contextlib
import mimetypes
import os
import platform
import re
import urllib.parse
import warnings
from uuid import uuid4

import httpx

from libs.http_headers import content_type_media_type
from services.entities.remote_file import FileInfo

try:
    import magic
except ImportError:
    if platform.system() == "Windows":
        warnings.warn(
            "To use python-magic guess MIMETYPE, you need to run `pip install python-magic-bin`", stacklevel=2
        )
    elif platform.system() == "Darwin":
        warnings.warn("To use python-magic guess MIMETYPE, you need to run `brew install libmagic`", stacklevel=2)
    elif platform.system() == "Linux":
        warnings.warn(
            "To use python-magic guess MIMETYPE, you need to run `sudo apt-get install libmagic1`", stacklevel=2
        )
    else:
        warnings.warn("To use python-magic guess MIMETYPE, you need to install `libmagic`", stacklevel=2)
    magic = None  # type: ignore[assignment]


class InvalidRemoteFileMetadataError(ValueError):
    pass


def remote_content_length(response: httpx.Response) -> int | None:
    """Return None only for an absent header. Reject malformed lengths during both probing and upload."""
    value = response.headers.get("Content-Length")
    if value is None:
        return None
    try:
        if not value.isascii() or not value.isdecimal():
            raise ValueError("Expected a non-negative decimal length")
        return int(value)
    except ValueError as error:
        raise InvalidRemoteFileMetadataError("The Content-Length header is invalid") from error


def guess_file_info_from_response(response: httpx.Response) -> FileInfo:
    url = str(response.url)
    # Try to extract filename from URL
    parsed_url = urllib.parse.urlparse(url)
    url_path = parsed_url.path
    # Decode percent-encoded characters in the path segment
    filename = urllib.parse.unquote(os.path.basename(url_path))

    # If filename couldn't be extracted, use Content-Disposition header
    if not filename:
        content_disposition = response.headers.get("Content-Disposition")
        if content_disposition:
            # A quoted filename may legitimately contain semicolons/spaces; an
            # unquoted one stops at the first parameter separator or whitespace.
            filename_match = re.search(r'filename="([^"]*)"|filename=([^;\s]+)', content_disposition)
            if filename_match:
                filename = filename_match.group(1) or filename_match.group(2) or ""

    # If still no filename, generate a unique one
    if not filename:
        unique_name = str(uuid4())
        filename = f"{unique_name}"

    # Guess MIME type from filename first, then URL
    mimetype, _ = mimetypes.guess_type(filename)
    if mimetype is None:
        mimetype, _ = mimetypes.guess_type(url)
    if mimetype is None:
        # If guessing fails, use Content-Type from response headers
        mimetype = content_type_media_type(response.headers.get("Content-Type", "application/octet-stream"))

    # Use python-magic to guess MIME type if still unknown or generic
    if mimetype == "application/octet-stream" and magic is not None:
        with contextlib.suppress(magic.MagicException):
            mimetype = magic.from_buffer(response.content[:1024], mime=True)

    extension = os.path.splitext(filename)[1]

    # Ensure filename has an extension
    if not extension:
        extension = mimetypes.guess_extension(mimetype) or ".bin"
        filename = f"{filename}{extension}"

    size = remote_content_length(response)
    return FileInfo(
        filename=filename,
        extension=extension,
        mimetype=mimetype,
        size=size if size is not None else -1,
    )
