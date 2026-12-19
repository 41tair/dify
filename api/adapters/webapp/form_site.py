"""Adapt an already admitted public form site without performing another App lookup."""

from configs import dify_config
from libs.helper import build_icon_url
from models.account import Tenant
from models.model import App, AppMode, Site
from repositories.app_definition_query_repository import map_site_configuration
from services.entities.feature_entities import FeatureModel
from services.system_feature_service import SystemFeatureService
from services.web_app_runtime_query_service import WebAppBootstrap, WebAppRuntimeRecord, project_web_site


def form_site_bootstrap(*, tenant: Tenant, app_model: App, site: Site, features: FeatureModel) -> WebAppBootstrap:
    """Preserve the form's selected App mode and icon signing after the form owner validates availability."""
    record = WebAppRuntimeRecord(
        app_id=app_model.id,
        tenant_id=tenant.id,
        mode=AppMode.value_of(app_model.mode).value,
        enable_site=app_model.enable_site,
        site=map_site_configuration(site),
        plan=tenant.plan,
        tenant_status=tenant.status.value,
        tenant_custom_config_json=tenant.custom_config,
    )
    return project_web_site(
        record,
        features=features,
        files_url=dify_config.FILES_URL,
        require_copyright_entitlement=SystemFeatureService.requires_webapp_copyright_entitlement(
            deployment_edition=dify_config.DEPLOYMENT_EDITION
        ),
        site_icon_url=build_icon_url(site.icon_type, site.icon),
        site_icon_unavailable=False,
    )
