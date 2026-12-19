"""Operations offered to a workspace key after deployment admission."""

from dataclasses import dataclass
from typing import Protocol

from pydantic import BaseModel, JsonValue

from services.knowledge_fs.product_dto import (
    KnowledgeFSAdmittedQueryRequest,
    KnowledgeFSQueryAdmissionResponse,
    KnowledgeFSQueryCreatePayload,
    KnowledgeFSSettingsPayload,
    KnowledgeFSSettingsUpdateResponse,
)
from services.knowledge_fs.product_remote import KnowledgeFSRemoteSSEResponse
from services.knowledge_fs.service_api_authorization import KnowledgeFSServiceApiAuthorizationService
from services.knowledge_fs.service_api_contracts import (
    KnowledgeFSServiceApiProfile,
)
from services.knowledge_fs.service_query_image_upload import ServiceQueryImageUpload


class ServiceOperations(Protocol):
    def admit_service_query(
        self, *, profile: KnowledgeFSServiceApiProfile, payload: KnowledgeFSQueryCreatePayload, stream_url: str
    ) -> KnowledgeFSQueryAdmissionResponse: ...

    def stream_query(
        self,
        *,
        capability_token: str,
        trace_id: str,
        payload: KnowledgeFSAdmittedQueryRequest,
    ) -> KnowledgeFSRemoteSSEResponse: ...

    def update_service_settings(
        self, *, profile: KnowledgeFSServiceApiProfile, payload: KnowledgeFSSettingsPayload
    ) -> KnowledgeFSSettingsUpdateResponse: ...

    def execute_service(
        self,
        *,
        profile: KnowledgeFSServiceApiProfile,
        operation_id: str,
        payload: BaseModel | None = None,
        query: tuple[tuple[str, str], ...] = (),
        bind_space_in_body: bool = False,
        resource_id: str | None = None,
        path_parameters: tuple[tuple[str, str], ...] = (),
        headers: tuple[tuple[str, str], ...] = (),
    ) -> JsonValue: ...


@dataclass(frozen=True, slots=True)
class KnowledgeFSServiceAPI:
    service_api_authorization: KnowledgeFSServiceApiAuthorizationService
    facade: ServiceOperations
    images: ServiceQueryImageUpload
