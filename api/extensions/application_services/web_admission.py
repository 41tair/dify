"""Compose Web admission with one Account verifier and one Passport store for all login flows."""

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy.orm import Session, sessionmaker

from configs import dify_config
from extensions.application_services.connection_store import guest_migration_enabled
from extensions.ext_redis import RedisClientWrapper
from libs.passport import PassportService
from repositories.account.repository import SQLAlchemyAccountRepository
from repositories.web_migration_repository import WebMigrationRepository
from repositories.web_passport_repository import WebPassportRepository
from repositories.webapp_access_query_repository import WebAppAccessQueryRepository
from services.app_task_service import AppTaskControlService
from services.enterprise.enterprise_service import EnterpriseService
from services.web_identity_service import WebIdentityService
from services.web_login_handoff import WebLoginHandoffService
from services.web_login_handoff_adapters import RedisWebLoginGrantStore
from services.web_migration_service import WebMigrationService
from services.web_passport_gateways import PassportTokenGateway
from services.web_passport_service import WebPassportService, WebPassportTokenGateway
from services.webapp_access_adapters import (
    EnterpriseWebAppAccessPolicyGateway,
    batch_get_enterprise_webapp_access_modes,
    batch_get_enterprise_webapp_user_permissions,
)
from services.webapp_access_query_service import WebAppAccessQueryService


@dataclass(frozen=True, slots=True)
class WebAdmissionServices:
    identities: WebIdentityService
    tokens: WebPassportTokenGateway
    passports: WebPassportService
    handoff: WebLoginHandoffService


def build_webapp_access(
    *, webapp_access_repository: WebAppAccessQueryRepository, webapp_auth_enabled: bool
) -> WebAppAccessQueryService:
    """Wire the live site query and Enterprise checks without performing external reads."""
    return WebAppAccessQueryService(
        access=webapp_access_repository,
        policy=EnterpriseWebAppAccessPolicyGateway(webapp_auth=EnterpriseService.WebAppAuth),
        webapp_auth_enabled=webapp_auth_enabled,
        get_access_modes=batch_get_enterprise_webapp_access_modes,
        get_user_permissions=batch_get_enterprise_webapp_user_permissions,
    )


def build_web_admission(
    *,
    database_client: sessionmaker[Session],
    accounts: SQLAlchemyAccountRepository,
    access: WebAppAccessQueryService,
    redis: RedisClientWrapper,
) -> WebAdmissionServices:
    """Share the configured Web login policy and token verifier without provisioning a user or opening a session."""
    enabled = dify_config.WEBAPP_ACCOUNT_PASSPORT_ENABLED
    identities = WebIdentityService(
        accounts=accounts, allow_console_login=enabled, allow_webapp_login=access.is_webapp_auth_enabled()
    )
    repository = WebPassportRepository(session_factory=database_client, generate_session_id=lambda: str(uuid4()))
    tokens = PassportTokenGateway(passport=PassportService())
    passports = WebPassportService(
        passports=repository,
        auth=access,
        tokens=tokens,
        identities=identities,
        account_passports_enabled=enabled,
        now=lambda: datetime.now(UTC),
        access_token_expire_minutes=dify_config.ACCESS_TOKEN_EXPIRE_MINUTES,
    )
    return WebAdmissionServices(
        identities=identities,
        tokens=tokens,
        passports=passports,
        handoff=WebLoginHandoffService(
            passports=passports,
            grants=RedisWebLoginGrantStore(redis=redis),
            onboarding=accounts,
            apps=repository,
            identities=identities,
            tokens=tokens,
            enabled=enabled,
            app_web_url=dify_config.APP_WEB_URL,
            console_web_url=dify_config.CONSOLE_WEB_URL,
            now=lambda: datetime.now(UTC),
        ),
    )


def build_web_migration(
    *, database_client: sessionmaker[Session], admission: WebAdmissionServices, tasks: AppTaskControlService
) -> WebMigrationService:
    """Share the admitted Web identity and run-stop transport without opening a session or authenticating a user."""
    return WebMigrationService(
        store=WebMigrationRepository(session_factory=database_client),
        passports=admission.passports,
        tokens=admission.tokens,
        identities=admission.identities,
        stop_guest_task=tasks.stop_guest_task,
        account_passports_enabled=guest_migration_enabled,
    )
