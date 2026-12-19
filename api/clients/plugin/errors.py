from libs.plugin_errors import PluginInvokeError


class PluginNotImplementedError(PluginInvokeError):
    """The plugin explicitly reports that an operation is not implemented."""
