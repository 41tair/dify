import os
import urllib.parse
from collections.abc import Callable, Generator
from mimetypes import guess_extension, guess_type
from uuid import uuid4

import httpx
from sqlalchemy.orm import Session

from adapters.files import remote_fetcher
from core.db.session_factory import session_factory
from extensions.ext_storage import storage
from graphon.file import File, FileTransferMethod, get_file_type_by_mime_type

# init tool_file_parser
from graphon.file.tool_file_parser import set_tool_file_manager_factory
from repositories.file.tool_file_repository import create_tool_file, read_runtime_tool_file
from runtime_contracts.file_reference import build_file_reference
from services.entities.file_access import StoredToolFile


class ToolFileManager:
    """Store tool blobs before metadata and open streams only after metadata reads finish."""

    def __init__(self, *, sessions: Callable[[], Session] | None = None) -> None:
        """Bind application sessions or use the worker's runtime session factory for Graphon."""
        self._sessions = sessions if sessions is not None else session_factory.create_session

    @staticmethod
    def _build_graph_file_reference(tool_file: StoredToolFile) -> File:
        extension = resolve_extension(filename=tool_file.name, mimetype=tool_file.mimetype)
        return File(
            file_type=get_file_type_by_mime_type(tool_file.mimetype),
            transfer_method=FileTransferMethod.TOOL_FILE,
            remote_url=tool_file.original_url,
            reference=build_file_reference(record_id=str(tool_file.id)),
            filename=tool_file.name,
            extension=extension,
            mime_type=tool_file.mimetype,
            size=tool_file.size,
            storage_key=tool_file.file_key,
        )

    def create_file_by_raw(
        self,
        *,
        user_id: str,
        tenant_id: str,
        conversation_id: str | None,
        file_binary: bytes,
        mimetype: str,
        filename: str | None = None,
    ) -> StoredToolFile:
        """Save bytes for a trusted owner, then publish the display name and committed metadata."""
        extension = resolve_extension(filename=filename, mimetype=mimetype)
        unique_name = uuid4().hex
        unique_filename = f"{unique_name}{extension}"
        # default just as before
        present_filename = unique_filename
        if filename is not None:
            has_extension = len(filename.split(".")) > 1
            # Add extension flexibly
            present_filename = filename if has_extension else f"{filename}{extension}"
        filepath = f"tools/{tenant_id}/{unique_filename}"
        storage.save(filepath, file_binary)

        return create_tool_file(
            self._sessions,
            user_id=user_id,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            file_key=filepath,
            mimetype=mimetype,
            name=present_filename,
            size=len(file_binary),
            original_url=None,
        )

    def create_file_by_url(
        self,
        user_id: str,
        tenant_id: str,
        file_url: str,
        conversation_id: str | None = None,
    ) -> StoredToolFile:
        """Fetch an authorized URL before storage and persist the origin only on successful download."""
        try:
            response = remote_fetcher.make_request("GET", file_url)
            response.raise_for_status()
            blob = response.content
        except httpx.TimeoutException as caught_error:
            raise ValueError(f"timeout when downloading file from {file_url}") from caught_error

        mimetype = (
            guess_type(file_url)[0]
            or response.headers.get("Content-Type", "").split(";")[0].strip()
            or "application/octet-stream"
        )
        url_filename = os.path.basename(urllib.parse.urlparse(file_url).path)
        extension = resolve_extension(filename=url_filename, mimetype=mimetype)
        unique_name = uuid4().hex
        filename = f"{unique_name}{extension}"
        filepath = f"tools/{tenant_id}/{filename}"
        storage.save(filepath, blob)
        return create_tool_file(
            self._sessions,
            user_id=user_id,
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            file_key=filepath,
            mimetype=mimetype,
            name=filename,
            size=len(blob),
            original_url=file_url,
        )

    def get_file_generator_by_tool_file_id(self, tool_file_id: str) -> tuple[Generator | None, File | None]:
        """Open a trusted runtime file after the metadata read, or return an empty pair on a miss."""
        tool_file = read_runtime_tool_file(self._sessions, file_id=tool_file_id)
        if not tool_file:
            return None, None

        stream = storage.load_stream(tool_file.file_key)

        return stream, self._build_graph_file_reference(tool_file)


def _factory() -> ToolFileManager:
    return ToolFileManager()


def resolve_extension(*, filename: str | None, mimetype: str) -> str:
    filename_extension = os.path.splitext(filename or "")[1].lower()
    if filename_extension:
        return filename_extension
    return guess_extension(mimetype) or ".bin"


set_tool_file_manager_factory(_factory)
