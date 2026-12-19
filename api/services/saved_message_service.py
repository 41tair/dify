from typing import Protocol

from services.entities.message_entities import SavedMessageActor, SavedMessagePage


class SavedMessageStore(Protocol):
    def pagination_by_last_id(
        self,
        *,
        app_id: str,
        actor: SavedMessageActor,
        last_id: str | None,
        limit: int,
    ) -> SavedMessagePage: ...

    def save(self, *, app_id: str, actor: SavedMessageActor, message_id: str) -> None: ...

    def delete(self, *, app_id: str, actor: SavedMessageActor, message_id: str) -> None: ...


class SavedMessageService:
    def __init__(self, *, saved_messages: SavedMessageStore) -> None:
        self._saved_messages = saved_messages

    def pagination_by_last_id(
        self,
        *,
        app_id: str,
        actor: SavedMessageActor,
        last_id: str | None,
        limit: int,
    ) -> SavedMessagePage:
        return self._saved_messages.pagination_by_last_id(
            app_id=app_id,
            actor=actor,
            last_id=last_id,
            limit=limit,
        )

    def save(self, *, app_id: str, actor: SavedMessageActor, message_id: str) -> None:
        self._saved_messages.save(app_id=app_id, actor=actor, message_id=message_id)

    def delete(self, *, app_id: str, actor: SavedMessageActor, message_id: str) -> None:
        self._saved_messages.delete(app_id=app_id, actor=actor, message_id=message_id)
