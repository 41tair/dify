"""Transport-neutral application errors for IM Contact synchronization."""


class IMWriteUnavailableError(RuntimeError):
    """An Organization-scoped write could not safely acquire or retain serialization."""


class IMChannelNotConfiguredError(Exception):
    """No current Channel exists for the requested owner."""


class IMSyncRevisionChangedError(RuntimeError):
    """The Channel revision changed while a sync run was being created."""


class IMSyncRunNotFoundError(RuntimeError):
    """The current Channel has no persisted synchronization run."""


class IMSyncDispatchUnavailableError(RuntimeError):
    """A persisted queued run could not be dispatched for asynchronous execution."""
