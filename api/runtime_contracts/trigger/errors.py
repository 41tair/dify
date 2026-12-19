"""Exceptions shared by plugin-daemon error decoding and trigger gateways."""

from core.plugin.impl.exc import PluginInvokeError


class TriggerProviderCredentialValidationError(ValueError):
    pass


class TriggerPluginInvokeError(PluginInvokeError):
    pass


class TriggerInvokeError(PluginInvokeError):
    pass


class EventIgnoreError(TriggerInvokeError):
    """
    Trigger event ignore error
    """


def decode_trigger_error(name: object, message: str) -> ValueError | None:
    """Preserve the SDK exception constructors for known trigger errors and leave other kinds to the daemon."""
    match name:
        case TriggerProviderCredentialValidationError.__name__:
            return TriggerProviderCredentialValidationError(message)
        case TriggerPluginInvokeError.__name__:
            return TriggerPluginInvokeError(description=message)
        case TriggerInvokeError.__name__:
            return TriggerInvokeError(message)
        case EventIgnoreError.__name__:
            return EventIgnoreError(description=message)
        case _:
            return None
