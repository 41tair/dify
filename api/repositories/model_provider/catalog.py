"""Read detached workspace selections and summary metadata without decrypting secrets."""

from collections import defaultdict

from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.orm import Session, sessionmaker

from enums.provider import ProviderQuotaType
from graphon.model_runtime.entities.model_entities import ModelType
from models.provider import (
    Provider,
    ProviderCredential,
    ProviderModel,
    ProviderModelCredential,
    ProviderType,
    TenantDefaultModel,
    TenantPreferredModelProvider,
)
from models.provider_ids import ModelProviderID
from runtime_contracts.provider_entities import CredentialConfiguration
from services.entities.model_provider_entities import ProviderSummaryState


class ModelCatalogRepository:
    def __init__(self, session_factory: sessionmaker[Session]):
        self._session_factory = session_factory

    def saved_default(self, tenant_id: str, model_type: ModelType) -> tuple[str, str] | None:
        """Read the saved provider and model names for this workspace, if present."""
        with self._session_factory() as session:
            row = session.execute(
                select(TenantDefaultModel.provider_name, TenantDefaultModel.model_name).where(
                    TenantDefaultModel.tenant_id == tenant_id, TenantDefaultModel.model_type == model_type
                )
            ).one_or_none()
        return (row.provider_name, row.model_name) if row else None

    def load_provider_summary_states(self, tenant_id: str) -> dict[str, ProviderSummaryState]:
        """Load workspace configuration metadata, including free quota row presence, without reading secrets."""
        with self._session_factory() as session:
            provider_rows = session.execute(
                select(
                    Provider.provider_name,
                    Provider.provider_type,
                    Provider.credential_id,
                    ProviderCredential.provider_name.label("credential_provider_name"),
                    ProviderCredential.credential_name,
                )
                .outerjoin(
                    ProviderCredential,
                    and_(
                        ProviderCredential.id == Provider.credential_id,
                        ProviderCredential.tenant_id == tenant_id,
                    ),
                )
                .where(
                    Provider.tenant_id == tenant_id,
                    Provider.is_valid.is_(True),
                    or_(
                        Provider.provider_type == ProviderType.CUSTOM,
                        and_(
                            Provider.provider_type == ProviderType.SYSTEM, Provider.quota_type == ProviderQuotaType.FREE
                        ),
                    ),
                )
            ).all()
            credential_rows = session.execute(
                select(
                    ProviderCredential.id,
                    ProviderCredential.provider_name,
                    ProviderCredential.credential_name,
                )
                .where(ProviderCredential.tenant_id == tenant_id)
                .order_by(
                    ProviderCredential.created_at.desc(),
                    ProviderCredential.id.desc(),
                )
            ).all()
            custom_model_rows = session.execute(
                select(ProviderModel.provider_name.label("provider_name"))
                .where(
                    ProviderModel.tenant_id == tenant_id,
                    ProviderModel.is_valid.is_(True),
                )
                .union(
                    select(ProviderModelCredential.provider_name.label("provider_name")).where(
                        ProviderModelCredential.tenant_id == tenant_id
                    )
                )
            ).all()
            preferred_provider_rows = session.execute(
                select(
                    TenantPreferredModelProvider.provider_name,
                    TenantPreferredModelProvider.preferred_provider_type,
                ).where(TenantPreferredModelProvider.tenant_id == tenant_id)
            ).all()

        states: defaultdict[str, ProviderSummaryState] = defaultdict(ProviderSummaryState)
        for credential in credential_rows:
            provider_name = str(ModelProviderID(credential.provider_name))
            states[provider_name].available_credentials.append(
                CredentialConfiguration(
                    credential_id=credential.id,
                    credential_name=credential.credential_name,
                )
            )

        for provider in provider_rows:
            provider_name = str(ModelProviderID(provider.provider_name))
            state = states[provider_name]
            if provider.provider_type == ProviderType.SYSTEM:
                state.has_free_quota = True
            elif not state.has_custom_provider or provider.provider_name == provider_name:
                state.has_custom_provider = True
                state.current_credential_id = provider.credential_id
                if (
                    provider.credential_provider_name is not None
                    and str(ModelProviderID(provider.credential_provider_name)) == provider_name
                ):
                    state.current_credential_name = provider.credential_name
                    state.current_credential_usable = True
                else:
                    state.current_credential_name = None
                    state.current_credential_usable = False

        for model in custom_model_rows:
            states[str(ModelProviderID(model.provider_name))].has_custom_models = True

        preferred_provider_priorities: dict[str, bool] = {}
        for preferred_provider in preferred_provider_rows:
            provider_name = str(ModelProviderID(preferred_provider.provider_name))
            is_canonical_row = preferred_provider.provider_name == provider_name
            if provider_name in preferred_provider_priorities and not is_canonical_row:
                continue
            preferred_provider_priorities[provider_name] = is_canonical_row
            states[provider_name].preferred_provider_type = preferred_provider.preferred_provider_type

        return dict(states)

    def remove_plugin_credentials(self, tenant_id: str, plugin_id: str) -> tuple[str, ...]:
        """After confirmed removal, detach provider references and return cache keys only after commit."""
        prefix = f"{plugin_id}/"
        with self._session_factory.begin() as session:
            session.execute(
                delete(TenantPreferredModelProvider).where(
                    TenantPreferredModelProvider.tenant_id == tenant_id,
                    TenantPreferredModelProvider.provider_name.startswith(prefix, autoescape=True),
                )
            )
            credentials = session.scalars(
                select(ProviderCredential.id).where(
                    ProviderCredential.tenant_id == tenant_id,
                    ProviderCredential.provider_name.startswith(prefix, autoescape=True),
                )
            ).all()
            if not credentials:
                return ()
            provider_ids = tuple(
                session.scalars(
                    select(Provider.id).where(
                        Provider.tenant_id == tenant_id,
                        Provider.provider_name.startswith(prefix, autoescape=True),
                        Provider.credential_id.in_(credentials),
                    )
                )
            )
            session.execute(
                update(Provider)
                .where(
                    Provider.tenant_id == tenant_id,
                    Provider.id.in_(provider_ids),
                    Provider.credential_id.in_(credentials),
                )
                .values(credential_id=None)
            )
            session.execute(
                delete(ProviderCredential).where(
                    ProviderCredential.tenant_id == tenant_id,
                    ProviderCredential.id.in_(credentials),
                )
            )
        return provider_ids
