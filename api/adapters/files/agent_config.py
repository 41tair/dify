"""Sign authorized Agent config assets using the existing file download routes."""

import mimetypes
import os.path
import urllib.parse

from adapters.files.file_runtime import create_dify_workflow_file_runtime
from adapters.files.signature import bind_file_uri, sign_tool_file_uri
from services.entities.file_grant_entities import FileContentRecord, FileKind


class AgentConfigFileSigner:
    def __init__(self, *, files_url: str) -> None:
        """Use the configured file origin only for Console links."""
        self._files_url = files_url

    def console_url(self, uri: str) -> str:
        """Bind a signed URI to the configured file origin."""
        return bind_file_uri(uri, self._files_url)

    def sign(self, *, kind: FileKind, file_id: str, metadata: FileContentRecord) -> str:
        """Sign an attached ToolFile or UploadFile for download."""
        if kind == FileKind.TOOL:
            extension = (
                os.path.splitext(metadata.name)[1].lower()
                or (mimetypes.guess_extension(metadata.mime_type) if metadata.mime_type else None)
                or os.path.splitext(metadata.storage_key)[1].lower()
                or ".bin"
            )
            uri = sign_tool_file_uri(tool_file_id=file_id, extension=extension)
            parsed = urllib.parse.urlsplit(uri)
            query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
            query.append(("as_attachment", "true"))
            uri = urllib.parse.urlunsplit(parsed._replace(query=urllib.parse.urlencode(query)))
        else:
            runtime = create_dify_workflow_file_runtime()
            uri = runtime.resolve_upload_file_uri(upload_file_id=file_id, as_attachment=True)

        return uri
