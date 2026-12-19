"""Resolve the request address for network policy previews and app errors."""

from flask import request

from configs import dify_config
from machinery.network_access import NetworkAccessClientIPUnavailableError, resolve_network_access_client_ip


def current_network_access_client_ip() -> str:
    """Return a verified address for the active request or fail if proxy trust is unknown."""
    trusted_proxy_cidrs = dify_config.NETWORK_ACCESS_TRUSTED_PROXY_CIDRS
    if not trusted_proxy_cidrs.strip():
        # This Cloud-only UI must never label an internal Docker/ALB socket peer
        # as the user's address when deployment trust configuration is missing.
        raise NetworkAccessClientIPUnavailableError("network access trusted proxies are not configured")
    return resolve_network_access_client_ip(request.environ, trusted_proxy_cidrs)
