from typing import Any, Self

from pydantic import AliasChoices, Field

from controllers.common.schema import register_response_schema_models
from controllers.web import web_ns
from controllers.web.error import WebAppNotFoundError
from controllers.web.wraps import WebApiResource
from enums.app import AppMode
from extensions.ext_application_services import application_services
from fields.base import ResponseModel
from libs.helper import dump_response
from services.entities.passport_entities import WebPassportApp, WebPassportEndUser
from services.web_app_runtime_query_service import WebAppBootstrap, WebAppRuntimeUnavailableError


class WebSiteResponse(ResponseModel):
    title: str
    chat_color_theme: str | None = None
    chat_color_theme_inverted: bool
    icon_type: str | None = None
    icon: str | None = None
    icon_background: str | None = None
    description: str | None = None
    copyright: str | None = None
    privacy_policy: str | None = None
    input_placeholder: str | None = None
    custom_disclaimer: str | None = None
    default_language: str | None = None
    prompt_public: bool | None = None
    show_workflow_steps: bool | None = None
    use_icon_as_answer_icon: bool | None = None
    icon_url: str | None = None


class WebModelConfigResponse(ResponseModel):
    opening_statement: str | None = None
    suggested_questions: Any = Field(
        default=None,
        validation_alias=AliasChoices("suggested_questions_list", "suggested_questions"),
    )
    suggested_questions_after_answer: Any = Field(
        default=None,
        validation_alias=AliasChoices("suggested_questions_after_answer_dict", "suggested_questions_after_answer"),
    )
    more_like_this: Any = Field(
        default=None,
        validation_alias=AliasChoices("more_like_this_dict", "more_like_this"),
    )
    model: Any = Field(default=None, validation_alias=AliasChoices("model_dict", "model"))
    user_input_form: Any = Field(
        default=None,
        validation_alias=AliasChoices("user_input_form_list", "user_input_form"),
    )
    pre_prompt: str | None = None


class WebAppCustomConfigResponse(ResponseModel):
    remove_webapp_brand: bool
    replace_webapp_logo: str | None = None


class WebAppSiteResponse(ResponseModel):
    app_id: str
    mode: AppMode
    end_user_id: str | None = None
    enable_site: bool
    site: WebSiteResponse
    model_config_: WebModelConfigResponse | None = Field(
        default=None, validation_alias="model_config", serialization_alias="model_config"
    )
    plan: str
    can_replace_logo: bool
    custom_config: WebAppCustomConfigResponse | None = None

    @classmethod
    def from_bootstrap(cls, bootstrap: WebAppBootstrap, *, end_user_id: str | None) -> Self:
        """Attach the admitted actor or leave it absent for public forms without exposing model configuration."""
        return cls.model_validate({**bootstrap._asdict(), "end_user_id": end_user_id})


register_response_schema_models(
    web_ns, WebSiteResponse, WebModelConfigResponse, WebAppCustomConfigResponse, WebAppSiteResponse
)


@web_ns.route("/site")
class AppSiteApi(WebApiResource):
    @web_ns.doc("Get App Site Info")
    @web_ns.doc(description="Retrieve app site information and configuration.")
    @web_ns.doc(
        responses={
            200: "Success",
            400: "Bad Request",
            401: "Unauthorized",
            403: "Forbidden",
            404: "App Not Found",
            500: "Internal Server Error",
        }
    )
    @web_ns.response(200, "Success", web_ns.models[WebAppSiteResponse.__name__])
    def get(self, app_model: WebPassportApp, end_user: WebPassportEndUser):
        """Load the admitted tenant and App site, attaching only the current browser actor."""
        try:
            bootstrap = application_services().web_app_runtime.get_bootstrap(
                app_model.id, tenant_id=app_model.tenant_id
            )
        except WebAppRuntimeUnavailableError:
            raise WebAppNotFoundError() from None

        return dump_response(WebAppSiteResponse, WebAppSiteResponse.from_bootstrap(bootstrap, end_user_id=end_user.id))
