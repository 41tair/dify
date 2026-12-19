"""Saved-message operations scoped to an admitted application and actor."""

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
