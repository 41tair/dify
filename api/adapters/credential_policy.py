"""Enterprise credential policy for workflow publication and non-Flask runtime callers."""

from collections.abc import Callable

from sqlalchemy.orm import Session

from configs import dify_config
from enums.credentials import PluginCredentialType


def is_credential_exists(
    credential_id: str,
    credential_type: PluginCredentialType,
    *,
    sessions: Callable[[], Session] | None = None,
    workspace_id: str | None = None,
) -> bool:
    """Release the read session before calling the plugin manager."""
    from repositories.credentials.query_repository import plugin_credential_exists

    if sessions is None:
        from core.db import session_factory

        sessions = session_factory.create_session
    with sessions() as session:
        return plugin_credential_exists(session, credential_id, credential_type, workspace_id=workspace_id)


def runtime_check_credential_policy_compliance(
    credential_id: str, provider: str, credential_type: PluginCredentialType, check_existence: bool = True
) -> None:
    if dify_config.ENTERPRISE_DISABLE_RUNTIME_CREDENTIAL_CHECK:
        return
    check_credential_policy_compliance(
        credential_id=credential_id, provider=provider, credential_type=credential_type, check_existence=check_existence
    )


def check_credential_policy_compliance(
    credential_id: str,
    provider: str,
    credential_type: PluginCredentialType,
    check_existence: bool = True,
    *,
    sessions: Callable[[], Session] | None = None,
    workspace_id: str | None = None,
) -> None:
    """
    Check credential policy compliance for the given credential ID.

    :param credential_id: The credential ID to check
    :param provider: The provider name
    :param credential_type: The type of credential (MODEL or TOOL)
    :param check_existence: Whether to check if credential exists in database first
    :raises ValueError: If credential policy compliance check fails
    """
    from services.enterprise.plugin_manager_service import (
        CheckCredentialPolicyComplianceRequest,
        PluginManagerService,
    )
    from services.system_feature_service import SystemFeatureService

    if not SystemFeatureService.is_plugin_manager_enabled() or not credential_id:
        return

    # Check if credential exists in database first (if requested)
    if check_existence:
        if not is_credential_exists(credential_id, credential_type, sessions=sessions, workspace_id=workspace_id):
            raise ValueError(f"Credential with id {credential_id} for provider {provider} not found.")

    # Check policy compliance
    PluginManagerService.check_credential_policy_compliance(
        CheckCredentialPolicyComplianceRequest(
            dify_credential_id=credential_id,
            provider=provider,
            credential_type=credential_type,
        )
    )
