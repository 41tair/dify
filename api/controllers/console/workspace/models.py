import logging
from typing import Any

from flask_restx import Resource
from pydantic import BaseModel, Field, field_validator

from controllers.common.fields import SimpleResultResponse, ValidationResultResponse
from controllers.common.rbac import RBACCheck, RBACPermission, Workspace
from controllers.common.schema import (
    query_params_from_model,
    register_enum_models,
    register_response_schema_models,
    register_schema_models,
)
from controllers.console import console_ns
from controllers.console.flask_admission import console_account_admission
from controllers.console.workspace.model_admission import (
    MODEL_ADMIN_ROLES,
)
from controllers.console.wraps import model_validate
from extensions.ext_application_services import application_services
from fields.base import ResponseModel
from graphon.model_runtime.entities.model_entities import ModelType, ParameterRule
from graphon.model_runtime.errors.validate import CredentialsValidateFailedError
from libs.helper import uuid_value
from machinery.context import RequestContext
from runtime_contracts.provider_entities import CredentialConfiguration, DefaultModelSetting
from services.entities.model_provider_entities import (
    DefaultModelResponse,
    ModelWithProviderEntityResponse,
    ProviderWithModelsResponse,
)

logger = logging.getLogger(__name__)


class ParserGetDefault(BaseModel):
    model_type: ModelType


class Inner(BaseModel):
    model_type: ModelType
    model: str | None = None
    provider: str | None = None


class ParserPostDefault(BaseModel):
    model_settings: list[Inner]


class ParserDeleteModels(BaseModel):
    model: str
    model_type: ModelType


class LoadBalancingPayload(BaseModel):
    configs: list[dict[str, Any]] | None = None
    enabled: bool | None = None


class ParserPostModels(BaseModel):
    model: str
    model_type: ModelType
    load_balancing: LoadBalancingPayload | None = None
    config_from: str | None = None
    credential_id: str | None = None

    @field_validator("credential_id")
    @classmethod
    def validate_credential_id(cls, value: str | None) -> str | None:
        if value is None:
            return value
        return uuid_value(value)


class ParserGetCredentials(BaseModel):
    model: str
    model_type: ModelType
    config_from: str | None = None
    credential_id: str | None = None

    @field_validator("credential_id")
    @classmethod
    def validate_get_credential_id(cls, value: str | None) -> str | None:
        if value is None:
            return value
        return uuid_value(value)


class ParserCredentialBase(BaseModel):
    model: str
    model_type: ModelType


class ParserCreateCredential(ParserCredentialBase):
    name: str | None = Field(default=None, max_length=30)
    credentials: dict[str, Any]


class ParserUpdateCredential(ParserCredentialBase):
    credential_id: str
    credentials: dict[str, Any]
    name: str | None = Field(default=None, max_length=30)

    @field_validator("credential_id")
    @classmethod
    def validate_update_credential_id(cls, value: str) -> str:
        return uuid_value(value)


class ParserDeleteCredential(ParserCredentialBase):
    credential_id: str

    @field_validator("credential_id")
    @classmethod
    def validate_delete_credential_id(cls, value: str) -> str:
        return uuid_value(value)


class ParserParameter(BaseModel):
    model: str


class ParserSwitch(BaseModel):
    model: str
    model_type: ModelType
    credential_id: str


class DefaultModelDataResponse(ResponseModel):
    data: DefaultModelResponse | None = None


class ProviderModelListResponse(ResponseModel):
    data: list[ModelWithProviderEntityResponse]


class AvailableModelListResponse(ResponseModel):
    data: list[ProviderWithModelsResponse]


class ModelLoadBalancingConfigResponse(ResponseModel):
    id: str
    name: str
    credentials: dict[str, Any]
    credential_id: str | None = None
    enabled: bool
    in_cooldown: bool
    ttl: int


class ModelLoadBalancingResponse(ResponseModel):
    enabled: bool
    configs: list[ModelLoadBalancingConfigResponse]


class ModelCredentialResponse(ResponseModel):
    credentials: dict[str, Any]
    current_credential_id: str | None = None
    current_credential_name: str | None = None
    load_balancing: ModelLoadBalancingResponse
    available_credentials: list[CredentialConfiguration]


class ModelParameterRuleListResponse(ResponseModel):
    data: list[ParameterRule]


register_schema_models(
    console_ns,
    ParserGetDefault,
    ParserPostDefault,
    ParserDeleteModels,
    ParserPostModels,
    ParserGetCredentials,
    ParserCreateCredential,
    ParserUpdateCredential,
    ParserDeleteCredential,
    ParserParameter,
    Inner,
    ParserSwitch,
)
register_response_schema_models(
    console_ns,
    SimpleResultResponse,
    ValidationResultResponse,
    DefaultModelDataResponse,
    ProviderModelListResponse,
    ModelCredentialResponse,
    ModelParameterRuleListResponse,
    AvailableModelListResponse,
)

register_enum_models(console_ns, ModelType)


@console_ns.route("/workspaces/current/default-model")
class DefaultModelApi(Resource):
    @console_ns.doc(params=query_params_from_model(ParserGetDefault))
    @console_ns.response(
        200, "Default model retrieved successfully", console_ns.models[DefaultModelDataResponse.__name__]
    )
    @console_account_admission()
    @model_validate(ParserGetDefault)
    def get(self, req_data: ParserGetDefault, request_context: RequestContext):
        default_model_entity = application_services().model_catalog.get_default_model_of_model_type(
            tenant_id=request_context.active_workspace_id, model_type=req_data.model_type
        )

        return DefaultModelDataResponse(data=default_model_entity).model_dump(mode="json")

    @console_ns.expect(console_ns.models[ParserPostDefault.__name__])
    @console_ns.response(200, "Success", console_ns.models[SimpleResultResponse.__name__])
    @console_account_admission(
        allowed_roles=MODEL_ADMIN_ROLES,
        initialize_after="rbac",
        rbac_checks=(RBACCheck(RBACPermission.PLUGIN_MODEL_CONFIG, Workspace()),),
    )
    @model_validate(ParserPostDefault)
    def post(self, req_data: ParserPostDefault, request_context: RequestContext):
        model_provider_service = application_services().model_settings.providers
        model_settings = [
            DefaultModelSetting(
                model_type=setting.model_type,
                provider=setting.provider,
                model=setting.model,
            )
            for setting in req_data.model_settings
            if setting.provider is not None and setting.model is not None
        ]
        model_provider_service.update_default_models(
            tenant_id=request_context.active_workspace_id, model_settings=model_settings
        )

        return SimpleResultResponse(result="success").model_dump(mode="json")


@console_ns.route("/workspaces/current/model-providers/<path:provider>/models")
class ModelProviderModelApi(Resource):
    @console_ns.response(
        200, "Provider models retrieved successfully", console_ns.models[ProviderModelListResponse.__name__]
    )
    @console_account_admission()
    def get(self, request_context: RequestContext, provider: str):
        models = application_services().model_catalog.models.by_provider(
            tenant_id=request_context.active_workspace_id, provider=provider
        )

        return ProviderModelListResponse(data=models).model_dump(mode="json")

    @console_ns.expect(console_ns.models[ParserPostModels.__name__])
    @console_ns.response(200, "Model updated successfully", console_ns.models[SimpleResultResponse.__name__])
    @console_account_admission(
        allowed_roles=MODEL_ADMIN_ROLES,
        initialize_after="rbac",
        rbac_checks=(RBACCheck(RBACPermission.PLUGIN_MODEL_CONFIG, Workspace()),),
    )
    @model_validate(ParserPostModels)
    def post(self, req_data: ParserPostModels, request_context: RequestContext, provider: str):
        balancing = req_data.load_balancing
        application_services().model_settings.configure(
            request_context.active_workspace_id,
            provider,
            req_data.model_type,
            req_data.model,
            req_data.config_from or "",
            req_data.credential_id,
            balancing.configs if balancing else None,
            balancing.enabled if balancing else None,
        )

        return SimpleResultResponse(result="success").model_dump(mode="json"), 200

    @console_ns.doc(params=query_params_from_model(ParserDeleteModels))
    @console_ns.response(204, "Model deleted successfully")
    @console_account_admission(
        allowed_roles=MODEL_ADMIN_ROLES,
        initialize_after="rbac",
        rbac_checks=(RBACCheck(RBACPermission.PLUGIN_MODEL_CONFIG, Workspace()),),
    )
    @model_validate(ParserDeleteModels)
    def delete(self, req_data: ParserDeleteModels, request_context: RequestContext, provider: str):
        model_provider_service = application_services().model_settings.providers
        model_provider_service.remove_model(
            tenant_id=request_context.active_workspace_id,
            provider=provider,
            model=req_data.model,
            model_type=req_data.model_type,
        )

        return "", 204


@console_ns.route("/workspaces/current/model-providers/<path:provider>/models/credentials")
class ModelProviderModelCredentialApi(Resource):
    @console_ns.doc(params=query_params_from_model(ParserGetCredentials))
    @console_ns.response(
        200,
        "Model credentials retrieved successfully",
        console_ns.models[ModelCredentialResponse.__name__],
    )
    @console_account_admission(
        allowed_roles=MODEL_ADMIN_ROLES,
        initialize_after="rbac",
        rbac_checks=(RBACCheck(RBACPermission.CREDENTIAL_MANAGE, Workspace()),),
    )
    @model_validate(ParserGetCredentials)
    def get(self, req_data: ParserGetCredentials, request_context: RequestContext, provider: str):
        details = application_services().model_settings.credential_details(
            request_context.active_workspace_id,
            provider,
            req_data.model_type,
            req_data.model,
            req_data.credential_id,
            req_data.config_from or "",
            request_context.account_id,
        )
        return ModelCredentialResponse.model_validate(details).model_dump(mode="json")

    @console_ns.expect(console_ns.models[ParserCreateCredential.__name__])
    @console_ns.response(201, "Model credential created successfully", console_ns.models[SimpleResultResponse.__name__])
    @console_account_admission(
        allowed_roles=MODEL_ADMIN_ROLES,
        initialize_after="rbac",
        rbac_checks=(RBACCheck(RBACPermission.CREDENTIAL_CREATE, Workspace()),),
    )
    @model_validate(ParserCreateCredential)
    def post(self, req_data: ParserCreateCredential, request_context: RequestContext, provider: str):
        model_provider_service = application_services().model_settings.providers

        try:
            model_provider_service.create_model_credential(
                tenant_id=request_context.active_workspace_id,
                provider=provider,
                model=req_data.model,
                model_type=req_data.model_type,
                credentials=req_data.credentials,
                credential_name=req_data.name,
            )
        except CredentialsValidateFailedError as ex:
            logger.exception(
                "Failed to save model credentials, request_context.active_workspace_id: %s, model: %s, model_type: %s",
                request_context.active_workspace_id,
                req_data.model,
                req_data.model_type,
            )
            raise ValueError(str(ex)) from ex

        return SimpleResultResponse(result="success").model_dump(mode="json"), 201

    @console_ns.expect(console_ns.models[ParserUpdateCredential.__name__])
    @console_ns.response(200, "Model credential updated successfully", console_ns.models[SimpleResultResponse.__name__])
    @console_account_admission(
        allowed_roles=MODEL_ADMIN_ROLES,
        initialize_after="rbac",
        rbac_checks=(RBACCheck(RBACPermission.CREDENTIAL_MANAGE, Workspace()),),
    )
    @model_validate(ParserUpdateCredential)
    def put(self, req_data: ParserUpdateCredential, request_context: RequestContext, provider: str):
        model_provider_service = application_services().model_settings.providers

        try:
            model_provider_service.update_model_credential(
                tenant_id=request_context.active_workspace_id,
                provider=provider,
                model_type=req_data.model_type,
                model=req_data.model,
                credentials=req_data.credentials,
                credential_id=req_data.credential_id,
                credential_name=req_data.name,
            )
        except CredentialsValidateFailedError as ex:
            raise ValueError(str(ex)) from ex

        return SimpleResultResponse(result="success").model_dump(mode="json")

    @console_ns.doc(params=query_params_from_model(ParserDeleteCredential))
    @console_ns.response(204, "Credential deleted successfully")
    @console_account_admission(
        allowed_roles=MODEL_ADMIN_ROLES,
        initialize_after="rbac",
        rbac_checks=(RBACCheck(RBACPermission.CREDENTIAL_MANAGE, Workspace()),),
    )
    @model_validate(ParserDeleteCredential)
    def delete(self, req_data: ParserDeleteCredential, request_context: RequestContext, provider: str):
        model_provider_service = application_services().model_settings.providers
        model_provider_service.remove_model_credential(
            tenant_id=request_context.active_workspace_id,
            provider=provider,
            model_type=req_data.model_type,
            model=req_data.model,
            credential_id=req_data.credential_id,
        )

        return "", 204


@console_ns.route("/workspaces/current/model-providers/<path:provider>/models/credentials/switch")
class ModelProviderModelCredentialSwitchApi(Resource):
    @console_ns.expect(console_ns.models[ParserSwitch.__name__])
    @console_ns.response(200, "Success", console_ns.models[SimpleResultResponse.__name__])
    @console_account_admission(
        allowed_roles=MODEL_ADMIN_ROLES,
        initialize_after="rbac",
        rbac_checks=(RBACCheck(RBACPermission.CREDENTIAL_USE, Workspace()),),
    )
    @model_validate(ParserSwitch)
    def post(self, req_data: ParserSwitch, request_context: RequestContext, provider: str):
        service = application_services().model_settings.providers
        service.add_model_credential_to_model_list(
            tenant_id=request_context.active_workspace_id,
            provider=provider,
            model_type=req_data.model_type,
            model=req_data.model,
            credential_id=req_data.credential_id,
        )
        return SimpleResultResponse(result="success").model_dump(mode="json")


@console_ns.route(
    "/workspaces/current/model-providers/<path:provider>/models/enable", endpoint="model-provider-model-enable"
)
class ModelProviderModelEnableApi(Resource):
    @console_ns.expect(console_ns.models[ParserDeleteModels.__name__])
    @console_ns.response(200, "Success", console_ns.models[SimpleResultResponse.__name__])
    @console_account_admission(
        allowed_roles=MODEL_ADMIN_ROLES,
        initialize_after="role",
        rbac_checks=(RBACCheck(RBACPermission.PLUGIN_MODEL_CONFIG, Workspace()),),
    )
    @model_validate(ParserDeleteModels)
    def patch(self, req_data: ParserDeleteModels, request_context: RequestContext, provider: str):
        model_provider_service = application_services().model_settings.providers
        model_provider_service.enable_model(
            tenant_id=request_context.active_workspace_id,
            provider=provider,
            model=req_data.model,
            model_type=req_data.model_type,
        )

        return SimpleResultResponse(result="success").model_dump(mode="json")


@console_ns.route(
    "/workspaces/current/model-providers/<path:provider>/models/disable", endpoint="model-provider-model-disable"
)
class ModelProviderModelDisableApi(Resource):
    @console_ns.expect(console_ns.models[ParserDeleteModels.__name__])
    @console_ns.response(200, "Success", console_ns.models[SimpleResultResponse.__name__])
    @console_account_admission(
        allowed_roles=MODEL_ADMIN_ROLES,
        initialize_after="role",
        rbac_checks=(RBACCheck(RBACPermission.PLUGIN_MODEL_CONFIG, Workspace()),),
    )
    @model_validate(ParserDeleteModels)
    def patch(self, req_data: ParserDeleteModels, request_context: RequestContext, provider: str):
        model_provider_service = application_services().model_settings.providers
        model_provider_service.disable_model(
            tenant_id=request_context.active_workspace_id,
            provider=provider,
            model=req_data.model,
            model_type=req_data.model_type,
        )

        return SimpleResultResponse(result="success").model_dump(mode="json")


class ParserValidate(BaseModel):
    model: str
    model_type: ModelType
    credentials: dict[str, Any]


register_schema_models(console_ns, ParserSwitch, ParserValidate)


@console_ns.route("/workspaces/current/model-providers/<path:provider>/models/credentials/validate")
class ModelProviderModelValidateApi(Resource):
    @console_ns.expect(console_ns.models[ParserValidate.__name__])
    @console_ns.response(
        200,
        "Model credentials validated successfully",
        console_ns.models[ValidationResultResponse.__name__],
    )
    @console_account_admission()
    @model_validate(ParserValidate)
    def post(self, req_data: ParserValidate, request_context: RequestContext, provider: str):
        model_provider_service = application_services().model_settings.providers

        result = True
        error = ""

        try:
            model_provider_service.validate_model_credentials(
                tenant_id=request_context.active_workspace_id,
                provider=provider,
                model=req_data.model,
                model_type=req_data.model_type,
                credentials=req_data.credentials,
            )
        except CredentialsValidateFailedError as ex:
            result = False
            error = str(ex)

        if not result:
            return ValidationResultResponse(result="error", error=error or "").model_dump(mode="json")

        return ValidationResultResponse(result="success").model_dump(mode="json")


@console_ns.route("/workspaces/current/model-providers/<path:provider>/models/parameter-rules")
class ModelProviderModelParameterRuleApi(Resource):
    @console_ns.doc(params=query_params_from_model(ParserParameter))
    @console_ns.response(
        200,
        "Model parameter rules retrieved successfully",
        console_ns.models[ModelParameterRuleListResponse.__name__],
    )
    @console_account_admission()
    @model_validate(ParserParameter)
    def get(self, req_data: ParserParameter, request_context: RequestContext, provider: str):
        parameter_rules = application_services().model_catalog.providers.get_model_parameter_rules(
            tenant_id=request_context.active_workspace_id, provider=provider, model=req_data.model
        )

        return ModelParameterRuleListResponse(data=parameter_rules).model_dump(mode="json")


@console_ns.route("/workspaces/current/models/model-types/<string:model_type>")
class ModelProviderAvailableModelApi(Resource):
    @console_ns.response(
        200, "Available models retrieved successfully", console_ns.models[AvailableModelListResponse.__name__]
    )
    @console_account_admission()
    def get(self, request_context: RequestContext, model_type: str):
        models = application_services().model_catalog.models.by_type(
            tenant_id=request_context.active_workspace_id, model_type=model_type
        )

        return AvailableModelListResponse(data=models).model_dump(mode="json")
