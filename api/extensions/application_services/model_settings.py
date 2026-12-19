"""Assemble workspace provider administration using the catalog's credential visibility owner."""

from sqlalchemy.orm import Session, sessionmaker

from adapters.model_catalog.settings import ProviderCommands
from repositories.model_provider.load_balancing import ModelLoadBalancingRepository
from services.billing_client import billing
from services.model_provider.settings import ModelCredentials, ModelSettingsService


def _checkout(provider: str, tenant_id: str, account_id: str, email: str) -> str:
    """Return the generated billing response URL for the admitted account."""
    return billing.model_provider_get_model_provider_payment_link(
        provider_name=provider, tenant_id=tenant_id, account_id=account_id, prefilled_email=email
    ).url


def build_model_settings(database: sessionmaker[Session], credentials: ModelCredentials) -> ModelSettingsService:
    """Bind session factories and clients only. Each operation resolves its own workspace."""
    return ModelSettingsService(
        providers=ProviderCommands(database),
        balancing=ModelLoadBalancingRepository(sessions=database),
        credentials=credentials,
        payment_link=_checkout,
    )
