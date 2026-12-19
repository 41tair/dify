"""Read native webhook HTTP bodies only after application admission."""

import logging
import mimetypes
from collections.abc import Callable, Mapping
from typing import Any

import orjson
from flask import Request
from werkzeug.datastructures import FileStorage
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.wsgi import get_input_stream

from domain.workflow.webhook_inputs import RawWebhookDataDict, WebhookRequestValidationError, webhook_content_type
from services.trigger.webhook_contracts import StoreWebhookFile

try:
    import magic
except ImportError:
    magic = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)


class WebhookRequestParser:
    def __init__(self, request: Request) -> None:
        """Bind the current request without consuming any part of its body."""
        self._request = request

    def read(self, store_file: StoreWebhookFile, max_body_size: int) -> RawWebhookDataDict:
        """Read the admitted request once, rejecting oversized or malformed JSON bodies.

        File parts are processed in request order. A failed upload remains absent
        and does not prevent later parts from being processed.
        """
        self._validate_body_size(max_body_size)

        data: RawWebhookDataDict = {
            "method": self._request.method,
            "headers": dict(self._request.headers),
            "query_params": dict(self._request.args),
            "body": {},
            "files": {},
        }

        # Extract and normalize content type
        content_type = webhook_content_type(data["headers"])

        # Route to appropriate extractor based on content type
        extractors: dict[str, Callable[[], tuple[dict[str, Any], dict[str, Any]]]] = {
            "application/json": self._extract_json_body,
            "application/x-www-form-urlencoded": self._extract_form_body,
            "multipart/form-data": lambda: self._extract_multipart_body(store_file),
            "application/octet-stream": lambda: self._extract_octet_stream_body(store_file),
            "text/plain": self._extract_text_body,
        }

        extractor = extractors.get(content_type)
        if not extractor:
            # Default to text/plain for unknown content types
            logger.warning("Unknown Content-Type: %s, treating as text/plain", content_type)
            extractor = self._extract_text_body

        # Extract body and files
        body_data, files_data = extractor()
        data["body"] = body_data
        data["files"] = files_data

        return data

    def _validate_body_size(self, max_body_size: int) -> None:
        """Reject oversized bodies before parsing or storing files.

        Cache a bounded read when the request has no declared body length so
        the body remains available to the extractors.
        """
        request_limit = self._request.max_content_length
        if request_limit is not None:
            max_body_size = min(max_body_size, request_limit)

        content_length = self._request.content_length
        if content_length is None:
            # Allow one extra byte to distinguish overflow from a body exactly at the limit.
            self._request.stream = get_input_stream(self._request.environ, max_content_length=max_body_size + 1)
            if len(self._request.get_data(cache=True)) > max_body_size:
                raise RequestEntityTooLarge(
                    f"Webhook request too large: body exceeds maximum allowed size of {max_body_size} bytes"
                )
        elif content_length > max_body_size:
            raise RequestEntityTooLarge(
                f"Webhook request too large: {content_length} bytes exceeds maximum allowed size "
                f"of {max_body_size} bytes"
            )

    def _extract_json_body(self) -> tuple[dict[str, Any], dict[str, Any]]:
        """Extract JSON body from self._request.

        Returns:
            tuple: (body_data, files_data) where:
                - body_data: Parsed JSON content
                - files_data: Empty dict (JSON requests don't contain files)

        Raises:
            ValueError: If JSON parsing fails
        """
        raw_body = self._request.get_data(cache=True)
        if not raw_body or raw_body.strip() == b"":
            return {}, {}

        try:
            body = orjson.loads(raw_body)
        except orjson.JSONDecodeError as exc:
            logger.warning("Failed to parse JSON body: %s", exc)
            message = f"{exc.msg}: line {exc.lineno} column {exc.colno} (char {exc.pos})"
            raise WebhookRequestValidationError(f"Invalid JSON body: {message}") from exc
        return body, {}

    def _extract_form_body(self) -> tuple[dict[str, Any], dict[str, Any]]:
        """Extract form-urlencoded body from self._request.

        Returns:
            tuple: (body_data, files_data) where:
                - body_data: Form data as key-value pairs
                - files_data: Empty dict (form-urlencoded requests don't contain files)
        """
        return dict(self._request.form), {}

    def _extract_multipart_body(self, store_file: StoreWebhookFile) -> tuple[dict[str, Any], dict[str, Any]]:
        """Extract multipart/form-data body and files from self._request.

        Args:
            store_file: Store each part under the admitted actor

        Returns:
            tuple: (body_data, files_data) where:
                - body_data: Form data as key-value pairs
                - files_data: Processed file objects indexed by field name
        """
        body = dict(self._request.form)
        files = self._process_file_uploads(self._request.files, store_file) if self._request.files else {}
        return body, files

    def _extract_octet_stream_body(self, store_file: StoreWebhookFile) -> tuple[dict[str, Any], dict[str, Any]]:
        """Extract binary data as file from self._request.

        Args:
            store_file: Store each part under the admitted actor

        Returns:
            tuple: (body_data, files_data) where:
                - body_data: Dict with 'raw' key containing file object or None
                - files_data: Empty dict
        """
        try:
            file_content = self._request.get_data()
            if file_content:
                mimetype = self._detect_binary_mimetype(file_content)
                file_obj = store_file(file_content, mimetype)
                return {"raw": file_obj.to_dict()}, {}
            else:
                return {"raw": None}, {}
        except Exception:
            logger.exception("Failed to process octet-stream data")
            return {"raw": None}, {}

    def _extract_text_body(self) -> tuple[dict[str, Any], dict[str, Any]]:
        """Extract text/plain body from self._request.

        Returns:
            tuple: (body_data, files_data) where:
                - body_data: Dict with 'raw' key containing text content
                - files_data: Empty dict (text requests don't contain files)
        """
        try:
            body = {"raw": self._request.get_data(as_text=True)}
        except Exception:
            logger.warning("Failed to extract text body")
            body = {"raw": ""}
        return body, {}

    @staticmethod
    def _detect_binary_mimetype(file_content: bytes) -> str:
        """Guess MIME type for binary payloads using python-magic when available."""
        if magic is not None:
            try:
                detected = magic.from_buffer(file_content[:1024], mime=True)
                if detected:
                    return detected
            except Exception:
                logger.debug("python-magic detection failed for octet-stream payload")
        return "application/octet-stream"

    def _process_file_uploads(self, files: Mapping[str, FileStorage], store_file: StoreWebhookFile) -> dict[str, Any]:
        """Process file uploads using the admitted file writer.

        Args:
            files: Flask request files object containing uploaded files
            store_file: Store a part under the admitted actor

        Returns:
            dict[str, Any]: Processed file objects indexed by field name
        """
        processed_files = {}

        for name, file in files.items():
            if file and file.filename:
                try:
                    file_content = file.stream.read()
                    mimetype = file.content_type or mimetypes.guess_type(file.filename)[0] or "application/octet-stream"
                    file_obj = store_file(file_content, mimetype)
                    processed_files[name] = file_obj.to_dict()
                except Exception:
                    logger.exception("Failed to process file upload '%s'", name)
                    # Continue processing other files

        return processed_files
