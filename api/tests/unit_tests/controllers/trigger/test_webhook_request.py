"""Native webhook transport reads the admitted request without converting typed values."""

from io import BytesIO

import pytest
from flask import Flask, request
from werkzeug.exceptions import RequestEntityTooLarge

from controllers.trigger.webhook_request import WebhookRequestParser
from domain.workflow.webhook_inputs import WebhookRequestValidationError


@pytest.fixture
def flask_app() -> Flask:
    return Flask(__name__)


@pytest.fixture
def parser() -> WebhookRequestParser:
    return WebhookRequestParser(request)


class TestWebhookRequestParser:
    def test_rejects_oversized_request(self, parser: WebhookRequestParser, flask_app: Flask) -> None:
        with flask_app.test_request_context("/webhook", method="POST", data="ab"):
            with pytest.raises(RequestEntityTooLarge):
                parser.read(1)

    def test_accepts_streamed_form_at_body_limit(self, parser: WebhookRequestParser, flask_app: Flask) -> None:
        body = b"message=hello"
        with flask_app.test_request_context(
            "/webhook",
            method="POST",
            content_type="application/x-www-form-urlencoded",
            input_stream=BytesIO(body),
            environ_overrides={"wsgi.input_terminated": True},
        ):
            del request.environ["CONTENT_LENGTH"]
            assert request.content_length is None
            assert parser.read(len(body))["body"] == {"message": "hello"}

    def test_extract_webhook_data_json(self, parser: WebhookRequestParser) -> None:
        """Test webhook data extraction from JSON request."""
        app = Flask(__name__)
        with app.test_request_context(
            "/webhook",
            method="POST",
            headers={"Content-Type": "application/json", "Authorization": "Bearer token"},
            query_string="version=1&format=json",
            json={"message": "hello", "count": 42},
        ):
            webhook_data = parser.read(1024)
            assert webhook_data["method"] == "POST"
            assert webhook_data["headers"]["Authorization"] == "Bearer token"
            assert webhook_data["query_params"]["version"] == "1"
            assert webhook_data["query_params"]["format"] == "json"
            assert webhook_data["body"]["message"] == "hello"
            assert webhook_data["body"]["count"] == 42
            assert webhook_data["files"] == {}

    def test_extract_webhook_data_query_params_remain_strings(self, parser: WebhookRequestParser) -> None:
        """Query parameters should be extracted as raw strings without automatic conversion."""
        app = Flask(__name__)
        with app.test_request_context(
            "/webhook",
            method="GET",
            headers={"Content-Type": "application/json"},
            query_string="count=42&threshold=3.14&enabled=true&note=text",
        ):
            webhook_data = parser.read(1024)
            assert webhook_data["query_params"]["count"] == "42"
            assert webhook_data["query_params"]["threshold"] == "3.14"
            assert webhook_data["query_params"]["enabled"] == "true"
            assert webhook_data["query_params"]["note"] == "text"

    def test_extract_webhook_data_form_urlencoded(self, parser: WebhookRequestParser) -> None:
        """Test webhook data extraction from form URL encoded request."""
        app = Flask(__name__)
        with app.test_request_context(
            "/webhook",
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data={"username": "test", "password": "secret"},
        ):
            webhook_data = parser.read(1024)
            assert webhook_data["method"] == "POST"
            assert webhook_data["body"]["username"] == "test"
            assert webhook_data["body"]["password"] == "secret"

    def test_extract_webhook_data_raw_text(self, parser: WebhookRequestParser) -> None:
        """Test webhook data extraction from raw text request."""
        app = Flask(__name__)
        with app.test_request_context(
            "/webhook", method="POST", headers={"Content-Type": "text/plain"}, data="raw text content"
        ):
            webhook_data = parser.read(1024)
            assert webhook_data["method"] == "POST"
            assert webhook_data["body"]["raw"] == "raw text content"

    def test_extract_webhook_data_invalid_json(self, parser: WebhookRequestParser) -> None:
        """Test webhook data extraction with invalid JSON."""
        app = Flask(__name__)
        with app.test_request_context(
            "/webhook", method="POST", headers={"Content-Type": "application/json"}, data="invalid json"
        ):
            with pytest.raises(WebhookRequestValidationError, match="Invalid JSON body"):
                parser.read(1024)

    @pytest.mark.parametrize("raw", [b"null", b"[]", b"true", b"42", b'"text"'])
    # spec: trigger-webhooks/json-body-validates-strict-types-and-allows-empty-body
    def test_rejects_non_object_json(self, parser: WebhookRequestParser, flask_app: Flask, raw: bytes) -> None:
        with flask_app.test_request_context("/webhook", method="POST", data=raw, content_type="application/json"):
            with pytest.raises(WebhookRequestValidationError, match="Invalid JSON body"):
                parser.read(1024)

    def test_empty_binary_body(self, parser: WebhookRequestParser, flask_app: Flask) -> None:
        with flask_app.test_request_context(
            "/webhook", method="POST", content_type="application/octet-stream", data=b""
        ):
            result = parser.read(1024)
        assert result["body"] == {"raw": None}
        assert result["files"] == {}

    @pytest.mark.parametrize("content", [b"", b"   ", b"{}"])
    def test_omitted_type_defaults_to_json(
        self, parser: WebhookRequestParser, flask_app: Flask, content: bytes
    ) -> None:
        with flask_app.test_request_context("/webhook", method="POST", data=content):
            assert parser.read(1024)["body"] == {}
