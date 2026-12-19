"""Deployment availability of the KnowledgeFS product surfaces."""

from dataclasses import dataclass

from configs import dify_config
from enums import DeploymentEdition


@dataclass(frozen=True)
class KnowledgeFSFeatures:
    enabled: bool
    upload_enabled: bool
    # Deployment configuration only; sandbox protocol readiness is checked at run admission.
    agent_enabled: bool


def get_knowledge_fs_features() -> KnowledgeFSFeatures:
    """Resolve server-side KnowledgeFS availability for product surfaces."""
    enabled = bool(
        dify_config.KNOWLEDGE_FS_ENABLED
        and (
            dify_config.DEPLOYMENT_EDITION in {DeploymentEdition.CLOUD, DeploymentEdition.ENTERPRISE}
            or dify_config.KNOWLEDGE_FS_COMMUNITY_DEV_ENABLED
        )
    )
    upload_enabled = bool(
        enabled
        and dify_config.KNOWLEDGE_FS_BASE_URL
        and dify_config.KNOWLEDGE_FS_CAPABILITY_V2_ENABLED
        and dify_config.KNOWLEDGE_FS_CAPABILITY_V2_SIGNING_KID
        and dify_config.KNOWLEDGE_FS_CAPABILITY_V2_PRIVATE_KEY_PEM
    )
    return KnowledgeFSFeatures(
        enabled=enabled,
        upload_enabled=upload_enabled,
        agent_enabled=bool(upload_enabled and dify_config.AGENT_SHELL_ENABLED),
    )


def knowledge_agent_access_enabled() -> bool:
    """Personal MCP connections require both switches, independently of sandbox shell readiness."""
    return bool(dify_config.KNOWLEDGE_AGENT_ACCESS_ENABLED) and get_knowledge_fs_features().enabled


def capability_key_cache_age(features: KnowledgeFSFeatures) -> int | None:
    """Return a public cache lifetime (including zero) only when v2 key publication is enabled."""
    if not features.enabled or not dify_config.KNOWLEDGE_FS_CAPABILITY_V2_ENABLED:
        return None
    return dify_config.KNOWLEDGE_FS_JWKS_CACHE_MAX_AGE_SECONDS


def _public_url(base: str | None, prefix: str, path: str) -> str:
    """Join a trusted deployment URL and a rooted product path, keeping the public prefix exactly once."""
    root = (base or "").strip().rstrip("/")
    return f"{root}{path}" if root.endswith(prefix) else f"{root}{prefix}{path}"


def knowledge_fs_console_api_url(path: str) -> str:
    """Return the browser URL for a KnowledgeFS path, relative when no console host is configured."""
    return _public_url(dify_config.CONSOLE_API_URL, "/console/api", path)


def knowledge_fs_service_api_url(path: str) -> str:
    """Return a Service API link for a KnowledgeFS path, relative when no public host is configured."""
    return _public_url(dify_config.SERVICE_API_URL, "/v1", path)
