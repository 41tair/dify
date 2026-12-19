"""Read an independent KnowledgeFS space and the workspace key's binding in one session."""

import sqlalchemy as sa
from sqlalchemy.orm import Session, sessionmaker

from models.enums import ApiTokenType
from models.knowledge_fs import (
    KnowledgeFSAuthorizationRevision,
    KnowledgeFSControlSpace,
    KnowledgeFSControlSpaceState,
    KnowledgeFSExternalAccessPolicy,
)
from models.model import ApiToken
from repositories.knowledge import dataset_api_key_bindings
from services.knowledge_fs.service_api_contracts import ServiceSpaceAccess


class SQLAlchemyServiceSpaceAccess:
    def __init__(self, session_maker: sessionmaker[Session]) -> None:
        """Retain only the session factory. Each lookup owns its connection."""
        self._session_maker = session_maker

    def lookup(self, *, api_token_id: str, tenant_id: str, control_space_id: str) -> ServiceSpaceAccess | None:
        """Return detached access facts for this tenant only, or None for a missing key, space or revision."""
        with self._session_maker() as session:
            row = session.execute(
                sa.select(
                    ApiToken.id.label("token_id"),
                    KnowledgeFSControlSpace.state,
                    KnowledgeFSControlSpace.knowledge_space_id,
                    KnowledgeFSControlSpace.knowledge_space_revision,
                    KnowledgeFSExternalAccessPolicy.service_api_enabled,
                    KnowledgeFSAuthorizationRevision.membership_epoch,
                    KnowledgeFSAuthorizationRevision.space_acl_epoch,
                    KnowledgeFSAuthorizationRevision.external_access_epoch,
                    KnowledgeFSAuthorizationRevision.content_policy_revision,
                )
                .select_from(ApiToken)
                .join(
                    KnowledgeFSControlSpace,
                    KnowledgeFSControlSpace.tenant_id == ApiToken.tenant_id,
                )
                .outerjoin(
                    KnowledgeFSExternalAccessPolicy,
                    sa.and_(
                        KnowledgeFSExternalAccessPolicy.tenant_id == KnowledgeFSControlSpace.tenant_id,
                        KnowledgeFSExternalAccessPolicy.control_space_id == KnowledgeFSControlSpace.id,
                    ),
                )
                .join(
                    KnowledgeFSAuthorizationRevision,
                    sa.and_(
                        KnowledgeFSAuthorizationRevision.tenant_id == KnowledgeFSControlSpace.tenant_id,
                        KnowledgeFSAuthorizationRevision.control_space_id == KnowledgeFSControlSpace.id,
                    ),
                )
                .where(
                    ApiToken.id == api_token_id,
                    ApiToken.tenant_id == tenant_id,
                    ApiToken.type == ApiTokenType.DATASET,
                    KnowledgeFSControlSpace.id == control_space_id,
                )
            ).one_or_none()
            if row is None:
                return None
            # Legacy dataset bindings do not grant access to a KnowledgeFS space with the same ID.
            scope = dataset_api_key_bindings.get_key_scope(session, api_token_id)
            return ServiceSpaceAccess(
                api_token_id=row.token_id,
                in_scope=scope.allows_knowledge_space(control_space_id),
                active=row.state is KnowledgeFSControlSpaceState.ACTIVE,
                service_api_enabled=bool(row.service_api_enabled),
                knowledge_space_id=row.knowledge_space_id,
                knowledge_space_revision=row.knowledge_space_revision,
                membership_epoch=row.membership_epoch,
                space_acl_epoch=row.space_acl_epoch,
                external_access_epoch=row.external_access_epoch,
                content_policy_revision=row.content_policy_revision,
            )
