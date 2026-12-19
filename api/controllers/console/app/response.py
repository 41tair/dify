"""Render Console App records at the HTTP boundary."""

from collections.abc import Mapping
from dataclasses import asdict

from flask import request

from configs import dify_config
from fields.app_fields import AppDetailWithSite
from libs.url_utils import normalize_api_base_url
from services.entities.app_entities import AppRecord


def app_detail_response(app: AppRecord) -> AppDetailWithSite:
    """Resolve transport URLs here so repositories work without a Flask request."""
    data = app_detail_urls(asdict(app))
    data["app_id"] = None
    return AppDetailWithSite.model_validate(data)


def app_detail_urls(data: Mapping[str, object]) -> dict[str, object]:
    """Populate a detached Console or trial response using configured URLs or the active request host."""
    api_base_url = normalize_api_base_url(dify_config.SERVICE_API_URL or request.host_url.rstrip("/"))
    site = data["site"]
    if isinstance(site, Mapping):
        site = {**site, "app_base_url": dify_config.APP_WEB_URL or request.url_root.rstrip("/")}
    return {**data, "api_base_url": api_base_url, "site": site}
