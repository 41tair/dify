"""Render Console App records at the HTTP boundary."""

from dataclasses import asdict

from controllers.common.app_urls import app_base_url, service_api_base_url
from fields.app_fields import AppDetailWithSite
from services.entities.app_entities import AppRecord


def app_detail_response(app: AppRecord) -> AppDetailWithSite:
    """Resolve transport URLs here so repositories work without a Flask request."""
    data = asdict(app)
    data["api_base_url"] = service_api_base_url()
    data["app_id"] = None
    if data["site"] is not None:
        data["site"]["app_base_url"] = app_base_url()
    return AppDetailWithSite.model_validate(data)
