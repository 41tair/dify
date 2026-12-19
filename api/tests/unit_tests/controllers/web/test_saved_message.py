from dataclasses import dataclass, field
from datetime import UTC, datetime
from inspect import unwrap
from unittest.mock import patch
from uuid import uuid4

import pytest
from flask import Flask
from werkzeug.exceptions import NotFound

import controllers.web.saved_message as module
from controllers.common.controller_schemas import SavedMessageCreatePayload, SavedMessageListQuery
from controllers.web.error import NotCompletionAppError
from graphon.file import File, FileTransferMethod, FileType
from models.model import AppMode
from services.entities.message_entities import (
    SavedMessageActor,
    SavedMessageFeedback,
    SavedMessageFileRecord,
    SavedMessagePage,
    SavedMessageRecord,
)
from services.errors.message import LastMessageNotExistsError, MessageNotExistsError
from services.saved_message_service import SavedMessageService
from tests.helpers.unit.web_passport import passport_app, passport_user

_INPUT_FILE_URL = "https://example.com/input.pdf"
_CREATED_AT = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def _record() -> SavedMessageRecord:
    input_file = File(
        file_id="66666666-6666-4666-8666-666666666666",
        file_type=FileType.DOCUMENT,
        transfer_method=FileTransferMethod.REMOTE_URL,
        remote_url=_INPUT_FILE_URL,
        filename="input.pdf",
        extension=".pdf",
        mime_type="application/pdf",
        size=12,
    )
    return SavedMessageRecord(
        id="55555555-5555-4555-8555-555555555555",
        inputs={"topic": "hello", "document": input_file},
        query="hello",
        answer="world",
        message_files=[
            SavedMessageFileRecord(
                id="77777777-7777-4777-8777-777777777777",
                filename="attachment.pdf",
                type="document",
                url="https://example.com/attachment.pdf",
                mime_type="application/pdf",
                size=34,
                transfer_method="remote_url",
                belongs_to="user",
                upload_file_id="88888888-8888-4888-8888-888888888888",
            )
        ],
        user_feedback=SavedMessageFeedback(rating="like"),
        created_at=_CREATED_AT,
    )


def _expected_record() -> dict[str, object]:
    return {
        "id": "55555555-5555-4555-8555-555555555555",
        "inputs": {
            "topic": "hello",
            "document": {
                "dify_model_identity": "__dify__file__",
                "id": "66666666-6666-4666-8666-666666666666",
                "type": "document",
                "transfer_method": "remote_url",
                "remote_url": _INPUT_FILE_URL,
                "reference": None,
                "filename": "input.pdf",
                "extension": ".pdf",
                "mime_type": "application/pdf",
                "size": 12,
                "related_id": None,
                "url": _INPUT_FILE_URL,
            },
        },
        "query": "hello",
        "answer": "world",
        "message_files": [
            {
                "id": "77777777-7777-4777-8777-777777777777",
                "filename": "attachment.pdf",
                "type": "document",
                "url": "https://example.com/attachment.pdf",
                "mime_type": "application/pdf",
                "size": 34,
                "transfer_method": "remote_url",
                "belongs_to": "user",
                "upload_file_id": "88888888-8888-4888-8888-888888888888",
            }
        ],
        "feedback": {"rating": "like"},
        "created_at": 1767323045,
    }


@dataclass
class _SavedMessages:
    reads: list[tuple[str, SavedMessageActor, str | None, int]] = field(default_factory=list)
    writes: list[tuple[str, SavedMessageActor, str]] = field(default_factory=list)
    deletes: list[tuple[str, SavedMessageActor, str]] = field(default_factory=list)
    missing: bool = False

    def pagination_by_last_id(
        self, *, app_id: str, actor: SavedMessageActor, last_id: str | None, limit: int
    ) -> SavedMessagePage:
        self.reads.append((app_id, actor, last_id, limit))
        if last_id:
            raise LastMessageNotExistsError("The last_id cursor does not belong to the current saved messages.")
        return SavedMessagePage(limit=limit, has_more=False, data=(_record(),))

    def save(self, *, app_id: str, actor: SavedMessageActor, message_id: str) -> None:
        if self.missing:
            raise MessageNotExistsError()
        self.writes.append((app_id, actor, message_id))

    def delete(self, *, app_id: str, actor: SavedMessageActor, message_id: str) -> None:
        self.deletes.append((app_id, actor, message_id))


@dataclass(frozen=True)
class _Services:
    saved_messages: SavedMessageService


@pytest.fixture
def saved_messages(app: Flask, monkeypatch: pytest.MonkeyPatch) -> _SavedMessages:
    records = _SavedMessages()
    monkeypatch.setitem(app.extensions, "application_services", _Services(SavedMessageService(saved_messages=records)))
    return records


_list_get = unwrap(module.SavedMessageListApi.get)
_list_post = unwrap(module.SavedMessageListApi.post)


class TestSavedMessageListApiGet:
    def test_non_completion_mode_raises(self, app: Flask, saved_messages: _SavedMessages) -> None:
        query = SavedMessageListQuery.model_validate({})
        with app.test_request_context("/saved-messages"), pytest.raises(NotCompletionAppError):
            _list_get(module.SavedMessageListApi(), query, passport_app(AppMode.CHAT), passport_user())

        assert not saved_messages.reads

    def test_happy_path(self, app: Flask, saved_messages: _SavedMessages) -> None:
        query = SavedMessageListQuery.model_validate({"limit": 20})
        app_model = passport_app(AppMode.COMPLETION)
        end_user = passport_user()

        with (
            app.test_request_context("/saved-messages?limit=20"),
            patch.object(File, "generate_url", return_value=_INPUT_FILE_URL),
        ):
            result = _list_get(module.SavedMessageListApi(), query, app_model, end_user)

        assert saved_messages.reads == [(app_model.id, SavedMessageActor.end_user(end_user.id), None, 20)]
        assert result == {"limit": 20, "has_more": False, "data": [_expected_record()]}

    def test_invalid_last_id_preserves_error_context(self, app: Flask, saved_messages: _SavedMessages) -> None:
        last_id = str(uuid4())
        description = "The last_id cursor does not belong to the current saved messages."
        query = SavedMessageListQuery.model_validate({"last_id": last_id})

        with (
            app.test_request_context(f"/saved-messages?last_id={last_id}"),
            pytest.raises(LastMessageNotExistsError, match="last_id") as raised,
        ):
            _list_get(module.SavedMessageListApi(), query, passport_app(AppMode.COMPLETION), passport_user())

        assert saved_messages.reads == [
            (passport_app(AppMode.COMPLETION).id, SavedMessageActor.end_user(passport_user().id), last_id, 20)
        ]
        assert raised.value.description == description


class TestSavedMessageListApiPost:
    def test_non_completion_mode_raises(self, app: Flask, saved_messages: _SavedMessages) -> None:
        payload = SavedMessageCreatePayload.model_validate({"message_id": str(uuid4())})
        with app.test_request_context("/saved-messages", method="POST"), pytest.raises(NotCompletionAppError):
            _list_post(module.SavedMessageListApi(), payload, passport_app(AppMode.CHAT), passport_user())

        assert not saved_messages.writes

    def test_save_success(self, app: Flask, saved_messages: _SavedMessages) -> None:
        message_id = str(uuid4())
        payload = SavedMessageCreatePayload.model_validate({"message_id": message_id})
        app_model = passport_app(AppMode.COMPLETION)
        end_user = passport_user()

        with app.test_request_context("/saved-messages", method="POST"):
            result = _list_post(module.SavedMessageListApi(), payload, app_model, end_user)

        assert saved_messages.writes == [(app_model.id, SavedMessageActor.end_user(end_user.id), message_id)]
        assert result == {"result": "success"}

    def test_save_not_found(self, app: Flask, saved_messages: _SavedMessages) -> None:
        saved_messages.missing = True
        payload = SavedMessageCreatePayload.model_validate({"message_id": str(uuid4())})

        with (
            app.test_request_context("/saved-messages", method="POST"),
            pytest.raises(NotFound, match="Message Not Exists"),
        ):
            _list_post(module.SavedMessageListApi(), payload, passport_app(AppMode.COMPLETION), passport_user())


class TestSavedMessageApi:
    def test_non_completion_mode_raises(self, app: Flask, saved_messages: _SavedMessages) -> None:
        message_id = uuid4()
        with (
            app.test_request_context(f"/saved-messages/{message_id}", method="DELETE"),
            pytest.raises(NotCompletionAppError),
        ):
            module.SavedMessageApi().delete(passport_app(AppMode.CHAT), passport_user(), message_id)

        assert not saved_messages.deletes

    def test_delete_success(self, app: Flask, saved_messages: _SavedMessages) -> None:
        message_id = uuid4()
        app_model = passport_app(AppMode.COMPLETION)
        end_user = passport_user()
        with app.test_request_context(f"/saved-messages/{message_id}", method="DELETE"):
            result = module.SavedMessageApi().delete(app_model, end_user, message_id)

        assert saved_messages.deletes == [(app_model.id, SavedMessageActor.end_user(end_user.id), str(message_id))]
        assert result == ("", 204)
