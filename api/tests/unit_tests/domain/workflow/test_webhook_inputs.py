"""Request validation is shared by draft and published webhook delivery."""

import pytest

from domain.workflow.webhook import ContentType, WebhookData
from domain.workflow.webhook_inputs import RawWebhookDataDict, WebhookRequestValidationError, validate_webhook_inputs


def _request() -> RawWebhookDataDict:
    return {"method": "POST", "headers": {}, "query_params": {}, "body": {}, "files": {}}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1234567890123456789", 1234567890123456789),
        ("9007199254740993", 9007199254740993),
        ("-9007199254740993", -9007199254740993),
        ("1e3", 1000),
        ("3.25", 3.25),
    ],
)
def test_query_numbers_preserve_precision(raw: str, expected: int | float) -> None:
    node = WebhookData.model_validate({"method": "POST", "params": [{"name": "n", "type": "number"}]})
    data = _request()
    data["query_params"] = {"n": raw, "other": "42"}
    assert validate_webhook_inputs(data, node)["query_params"] == {"n": expected, "other": "42"}
    assert data["query_params"]["n"] == raw


@pytest.mark.parametrize(
    ("kind", "raw"),
    [("number", n) for n in ("bad", "nan", "NaN", "inf", "-Infinity", "1e400")] + [("boolean", "maybe")],
)
def test_query_conversion_errors_identify_the_field(kind: str, raw: str) -> None:
    node = WebhookData.model_validate({"method": "post", "params": [{"name": "n", "type": kind}]})
    data = _request()
    data["query_params"]["n"] = raw
    with pytest.raises(WebhookRequestValidationError) as caught:
        validate_webhook_inputs(data, node)
    assert str(caught.value) == f"Parameter 'n' validation failed: Cannot convert '{raw}' to {kind}"


@pytest.mark.parametrize(
    ("kind", "valid", "invalid"),
    [
        ("string", "hello", 123),
        ("number", 42, "42"),
        ("number", 1.5, True),
        ("boolean", False, "true"),
        ("object", {"a": 1}, "a"),
        ("array[string]", ["a"], ["a", 1]),
        ("array[number]", [1, 2.5], [1, True]),
        ("array[number]", [1, 2], [1, "2"]),
        ("array[boolean]", [True, False], [True, "false"]),
        ("array[object]", [{"id": 3}], [{}, "x"]),
    ],
)
# spec: trigger-webhooks/json-body-validates-strict-types-and-allows-empty-body
def test_json_values_are_strict_and_optional(kind: str, valid: object, invalid: object) -> None:
    node = WebhookData.model_validate({"method": "post", "body": [{"name": "field", "type": kind}]})
    data = _request()
    assert validate_webhook_inputs(data, node)["body"] == {}
    data["body"] = {"field": valid, "other": "unchanged"}
    assert validate_webhook_inputs(data, node)["body"] == data["body"]
    data["body"]["field"] = invalid
    with pytest.raises(WebhookRequestValidationError, match="Parameter 'field' validation failed: Expected"):
        validate_webhook_inputs(data, node)


@pytest.mark.parametrize("method", ["get", "post"])
# spec: trigger-webhooks/method-or-content-type-mismatch-is-rejected
def test_metadata_precedes_required_fields(method: str) -> None:
    node = WebhookData.model_validate({"method": method, "headers": [{"name": "x", "required": True}]})
    data = _request()
    data["headers"]["Content-Type"] = "text/plain"
    message = "HTTP method mismatch" if method == "get" else "Content-type mismatch"
    with pytest.raises(WebhookRequestValidationError, match=message):
        validate_webhook_inputs(data, node)


def test_required_fields_are_checked_in_header_query_body_order() -> None:
    node = WebhookData.model_validate(
        {
            "method": "POST",
            "headers": [{"name": "x-api-key", "required": True}],
            "params": [{"name": "version", "required": True}],
            "body": [{"name": "name", "required": True}],
        }
    )
    data = _request()
    with pytest.raises(WebhookRequestValidationError, match="Required header missing: x-api-key"):
        validate_webhook_inputs(data, node)
    data["headers"]["X_API_KEY"] = "key"
    with pytest.raises(WebhookRequestValidationError, match="Required parameter missing: version"):
        validate_webhook_inputs(data, node)
    data["query_params"]["version"] = "v1"
    with pytest.raises(WebhookRequestValidationError, match="Required body parameter missing: name"):
        validate_webhook_inputs(data, node)


@pytest.mark.parametrize("kind", [ContentType.FORM_URLENCODED, ContentType.FORM_DATA])
@pytest.mark.parametrize("flag", ["true", "YES", "1", "false", "No", "0"])
def test_form_fields_use_primitive_conversions(kind: ContentType, flag: str) -> None:
    node = WebhookData.model_validate(
        {
            "method": "POST",
            "content_type": kind,
            "params": [{"name": "dry_run", "type": "boolean"}],
            "body": [{"name": "retries", "type": "number"}, {"name": "obj", "type": "object"}],
        }
    )
    data = _request()
    data["headers"]["content-type"] = f"{kind}; charset=UTF-8"
    data["query_params"]["dry_run"] = flag
    data["body"] = {"retries": "3", "extra": "hello"}
    result = validate_webhook_inputs(data, node)
    assert result["query_params"]["dry_run"] is (flag in ("true", "YES", "1"))
    assert result["body"] == {"retries": 3, "extra": "hello"}
    data["body"]["obj"] = "{}"
    with pytest.raises(WebhookRequestValidationError, match="Unsupported type"):
        validate_webhook_inputs(data, node)


@pytest.mark.parametrize("required", [False, True])
# spec: trigger-webhooks/form-urlencoded-and-multipart-requests-convert-primitives-and-extract-files
def test_multipart_files_are_separate_from_form_fields(required: bool) -> None:
    node = WebhookData.model_validate(
        {
            "method": "POST",
            "content_type": ContentType.FORM_DATA,
            "body": [{"name": "upload", "type": "file", "required": required}],
        }
    )
    data = _request()
    data["headers"]["Content-Type"] = "multipart/form-data; boundary=abc"
    data["body"]["upload"] = "ignored"
    if required:
        with pytest.raises(WebhookRequestValidationError, match="Required body parameter missing: upload"):
            validate_webhook_inputs(data, node)
    else:
        assert validate_webhook_inputs(data, node)["body"] == {}
    data["files"]["upload"] = {"id": "file"}
    validated = validate_webhook_inputs(data, node)
    assert validated["body"] == {}
    assert validated["files"] == {"upload": {"id": "file"}}


@pytest.mark.parametrize(("kind", "raw"), [(ContentType.TEXT, "hello"), (ContentType.BINARY, {"id": "file"})])
# spec: trigger-webhooks/text-and-binary-payloads-expose-raw-content
def test_required_raw_body(kind: ContentType, raw: object) -> None:
    node = WebhookData.model_validate(
        {
            "method": "POST",
            "content_type": kind,
            "body": [{"name": "value", "required": True}],
        }
    )
    data = _request()
    data["headers"]["Content-Type"] = kind
    data["body"]["raw"] = None
    with pytest.raises(WebhookRequestValidationError, match="Required body content missing"):
        validate_webhook_inputs(data, node)
    data["body"]["raw"] = raw
    assert validate_webhook_inputs(data, node)["body"] == {"raw": raw}
