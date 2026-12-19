"""Best-effort storage cleanup after the transaction deleting a snippet has committed."""

import logging
from dataclasses import dataclass

from extensions.ext_storage import Storage
from services.snippet.application import SnippetScope

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SnippetCleanup:
    storage: Storage
    archives: bool

    def __call__(self, scope: SnippetScope, keys: tuple[str, ...]) -> None:
        """Remove only the committed draft objects and corresponding archive prefix, logging storage errors."""
        for key in keys:
            try:
                self.storage.delete(key)
            except Exception:
                logger.exception("Failed to delete snippet draft variable storage object %s", key)
        if self.archives:
            self._delete_archive(scope)

    def _delete_archive(self, scope: SnippetScope) -> None:
        """Remove archived run files for exactly this tenant and snippet if storage is available."""
        from libs.archive_storage import ArchiveStorageNotConfiguredError, get_archive_storage

        prefix = f"{scope.tenant_id}/app_id={scope.id}/"
        try:
            archive_storage = get_archive_storage()
        except ArchiveStorageNotConfiguredError as e:
            logger.info("Archive storage not configured, skipping snippet archive file cleanup: %s", e)
            return

        try:
            keys = archive_storage.list_objects(prefix)
        except Exception:
            logger.exception("Failed to list snippet archive files for prefix %s", prefix)
            return

        for key in keys:
            try:
                archive_storage.delete_object(key)
            except Exception:
                logger.exception("Failed to delete snippet archive file %s", key)
