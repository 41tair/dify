"""External app URLs as seen by the current HTTP request."""

from flask import request

from configs import dify_config
from libs.url_utils import normalize_api_base_url


def app_base_url() -> str:
    return dify_config.APP_WEB_URL or request.url_root.rstrip("/")


def service_api_base_url() -> str:
    return normalize_api_base_url(dify_config.SERVICE_API_URL or request.host_url.rstrip("/"))
