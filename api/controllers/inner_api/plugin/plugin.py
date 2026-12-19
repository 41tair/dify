import re

from flask_restx import Resource

from controllers.console.wraps import setup_required
from controllers.inner_api import inner_api_ns
from controllers.inner_api.plugin.response import PluginResponse, plugin_stream
from controllers.inner_api.plugin.wraps import get_user_tenant, plugin_data
from controllers.inner_api.wraps import plugin_inner_api_only
from extensions.ext_application_services import application_services
from graphon.model_runtime.errors.invoke import (
    InvokeConnectionError,
    InvokeRateLimitError,
    InvokeServerUnavailableError,
)
from graphon.model_runtime.utils.encoders import jsonable_encoder
from services.entities.file_request import RequestRequestDownloadFile, RequestRequestUploadFile
from services.plugin.invocation_contracts import (
    RequestFetchAppInfo,
    RequestInvokeApp,
    RequestInvokeDatasource,
    RequestInvokeEncrypt,
    RequestInvokeLLM,
    RequestInvokeLLMWithStructuredOutput,
    RequestInvokeModeration,
    RequestInvokeMultimodalEmbedding,
    RequestInvokeParameterExtractorNode,
    RequestInvokeQuestionClassifierNode,
    RequestInvokeRerank,
    RequestInvokeSpeech2Text,
    RequestInvokeSummary,
    RequestInvokeTextEmbedding,
    RequestInvokeTool,
    RequestInvokeTTS,
    RequestListModels,
)


def _model_invocation_error_response(error: Exception) -> dict[str, object]:
    """Return a backwards-compatible envelope with safe retry classification."""

    message = str(error)
    normalized = message.lower()
    if (
        isinstance(error, InvokeRateLimitError)
        or "resource_exhausted" in normalized
        or "rate limit" in normalized
        or re.search(r"\b429\b", normalized)
    ):
        error_code = "rate_limited"
        retryable = True
        status = 429
    elif "timed out" in normalized or "timeout" in normalized:
        error_code = "timeout"
        retryable = True
        status = 504
    elif (
        isinstance(error, InvokeConnectionError | InvokeServerUnavailableError)
        or "connection error" in normalized
        or "temporarily unavailable" in normalized
    ):
        error_code = "unavailable"
        retryable = True
        status = 503
    else:
        error_code = "invocation_failed"
        retryable = False
        status = None

    response: dict[str, object] = {
        "data": None,
        "error": message,
        "error_code": error_code,
        "retryable": retryable,
    }
    if status is not None:
        response["status"] = status
    return response


@inner_api_ns.route("/invoke/llm")
class PluginInvokeLLMApi(Resource):
    @get_user_tenant
    @setup_required
    @plugin_inner_api_only
    @plugin_data(payload_type=RequestInvokeLLM)
    @inner_api_ns.doc("plugin_invoke_llm")
    @inner_api_ns.doc(description="Invoke LLM models through plugin interface")
    @inner_api_ns.doc(
        responses={
            200: "LLM invocation successful (streaming response)",
            401: "Unauthorized - invalid API key",
            404: "Service not available",
        }
    )
    def post(self, user_id: str, tenant_id: str, payload: RequestInvokeLLM):
        return plugin_stream(application_services().plugin_bridge.models.invoke_llm(user_id, tenant_id, payload))


@inner_api_ns.route("/invoke/llm/structured-output")
class PluginInvokeLLMWithStructuredOutputApi(Resource):
    @get_user_tenant
    @setup_required
    @plugin_inner_api_only
    @plugin_data(payload_type=RequestInvokeLLMWithStructuredOutput)
    @inner_api_ns.doc("plugin_invoke_llm_structured")
    @inner_api_ns.doc(description="Invoke LLM models with structured output through plugin interface")
    @inner_api_ns.doc(
        responses={
            200: "LLM structured output invocation successful (streaming response)",
            401: "Unauthorized - invalid API key",
            404: "Service not available",
        }
    )
    def post(self, user_id: str, tenant_id: str, payload: RequestInvokeLLMWithStructuredOutput):
        return plugin_stream(
            application_services().plugin_bridge.models.invoke_llm_with_structured_output(user_id, tenant_id, payload)
        )


@inner_api_ns.route("/invoke/text-embedding")
class PluginInvokeTextEmbeddingApi(Resource):
    @get_user_tenant
    @setup_required
    @plugin_inner_api_only
    @plugin_data(payload_type=RequestInvokeTextEmbedding)
    @inner_api_ns.doc("plugin_invoke_text_embedding")
    @inner_api_ns.doc(description="Invoke text embedding models through plugin interface")
    @inner_api_ns.doc(
        responses={
            200: "Text embedding successful",
            401: "Unauthorized - invalid API key",
            404: "Service not available",
        }
    )
    def post(self, user_id: str, tenant_id: str, payload: RequestInvokeTextEmbedding):
        try:
            return jsonable_encoder(
                PluginResponse(
                    data=application_services().plugin_bridge.models.invoke_text_embedding(
                        user_id=user_id,
                        tenant_id=tenant_id,
                        payload=payload,
                    )
                )
            )
        except Exception as e:
            return _model_invocation_error_response(e)


@inner_api_ns.route("/invoke/multimodal-embedding")
class PluginInvokeMultimodalEmbeddingApi(Resource):
    @get_user_tenant
    @setup_required
    @plugin_inner_api_only
    @plugin_data(payload_type=RequestInvokeMultimodalEmbedding)
    @inner_api_ns.doc("plugin_invoke_multimodal_embedding")
    @inner_api_ns.doc(description="Invoke multimodal embedding models through Dify model management")
    @inner_api_ns.doc(
        responses={
            200: "Multimodal embedding successful",
            401: "Unauthorized - invalid API key",
            404: "Service not available",
        }
    )
    def post(self, user_id: str, tenant_id: str, payload: RequestInvokeMultimodalEmbedding):
        try:
            return jsonable_encoder(
                PluginResponse(
                    data=application_services().plugin_bridge.models.invoke_multimodal_embedding(
                        user_id=user_id,
                        tenant_id=tenant_id,
                        payload=payload,
                    )
                )
            )
        except Exception as e:
            return jsonable_encoder(PluginResponse(error=str(e)))


@inner_api_ns.route("/invoke/rerank")
class PluginInvokeRerankApi(Resource):
    @get_user_tenant
    @setup_required
    @plugin_inner_api_only
    @plugin_data(payload_type=RequestInvokeRerank)
    @inner_api_ns.doc("plugin_invoke_rerank")
    @inner_api_ns.doc(description="Invoke rerank models through plugin interface")
    @inner_api_ns.doc(
        responses={200: "Rerank successful", 401: "Unauthorized - invalid API key", 404: "Service not available"}
    )
    def post(self, user_id: str, tenant_id: str, payload: RequestInvokeRerank):
        try:
            return jsonable_encoder(
                PluginResponse(
                    data=application_services().plugin_bridge.models.invoke_rerank(
                        user_id=user_id,
                        tenant_id=tenant_id,
                        payload=payload,
                    )
                )
            )
        except Exception as e:
            return jsonable_encoder(PluginResponse(error=str(e)))


@inner_api_ns.route("/invoke/model-catalog")
class PluginModelCatalogApi(Resource):
    @get_user_tenant
    @setup_required
    @plugin_inner_api_only
    @plugin_data(payload_type=RequestListModels)
    @inner_api_ns.doc("plugin_model_catalog")
    @inner_api_ns.doc(description="List tenant-active models managed by Dify")
    @inner_api_ns.doc(
        responses={
            200: "Model catalog lookup successful",
            401: "Unauthorized - invalid API key",
            404: "Service not available",
        }
    )
    def post(self, user_id: str, tenant_id: str, payload: RequestListModels):
        try:
            return jsonable_encoder(
                PluginResponse(
                    data=application_services().plugin_bridge.models.list_models(
                        tenant_id=tenant_id,
                        user_id=user_id,
                        payload=payload,
                    )
                )
            )
        except Exception as e:
            return jsonable_encoder(PluginResponse(error=str(e)))


@inner_api_ns.route("/invoke/datasource")
class PluginInvokeDatasourceApi(Resource):
    """Invoke an installed datasource with credentials resolved inside Dify."""

    @get_user_tenant
    @setup_required
    @plugin_inner_api_only
    @plugin_data(payload_type=RequestInvokeDatasource)
    @inner_api_ns.doc("plugin_invoke_datasource")
    @inner_api_ns.doc(description="Invoke datasource plugins through Dify credential management")
    @inner_api_ns.doc(
        responses={
            200: "Datasource invocation successful (streaming response)",
            401: "Unauthorized - invalid API key",
            404: "Datasource provider, datasource, or credential not found",
        }
    )
    def post(
        self,
        user_id: str,
        tenant_id: str,
        payload: RequestInvokeDatasource,
    ):
        response = application_services().plugin_bridge.datasources.invoke(
            user_id=user_id,
            tenant_id=tenant_id,
            payload=payload,
        )
        return plugin_stream(response)


@inner_api_ns.route("/invoke/tts")
class PluginInvokeTTSApi(Resource):
    @get_user_tenant
    @setup_required
    @plugin_inner_api_only
    @plugin_data(payload_type=RequestInvokeTTS)
    @inner_api_ns.doc("plugin_invoke_tts")
    @inner_api_ns.doc(description="Invoke text-to-speech models through plugin interface")
    @inner_api_ns.doc(
        responses={
            200: "TTS invocation successful (streaming response)",
            401: "Unauthorized - invalid API key",
            404: "Service not available",
        }
    )
    def post(self, user_id: str, tenant_id: str, payload: RequestInvokeTTS):
        return plugin_stream(application_services().plugin_bridge.models.invoke_tts(user_id, tenant_id, payload))


@inner_api_ns.route("/invoke/speech2text")
class PluginInvokeSpeech2TextApi(Resource):
    @get_user_tenant
    @setup_required
    @plugin_inner_api_only
    @plugin_data(payload_type=RequestInvokeSpeech2Text)
    @inner_api_ns.doc("plugin_invoke_speech2text")
    @inner_api_ns.doc(description="Invoke speech-to-text models through plugin interface")
    @inner_api_ns.doc(
        responses={200: "Speech2Text successful", 401: "Unauthorized - invalid API key", 404: "Service not available"}
    )
    def post(self, user_id: str, tenant_id: str, payload: RequestInvokeSpeech2Text):
        try:
            return jsonable_encoder(
                PluginResponse(
                    data=application_services().plugin_bridge.models.invoke_speech2text(
                        user_id=user_id,
                        tenant_id=tenant_id,
                        payload=payload,
                    )
                )
            )
        except Exception as e:
            return jsonable_encoder(PluginResponse(error=str(e)))


@inner_api_ns.route("/invoke/moderation")
class PluginInvokeModerationApi(Resource):
    @get_user_tenant
    @setup_required
    @plugin_inner_api_only
    @plugin_data(payload_type=RequestInvokeModeration)
    @inner_api_ns.doc("plugin_invoke_moderation")
    @inner_api_ns.doc(description="Invoke moderation models through plugin interface")
    @inner_api_ns.doc(
        responses={200: "Moderation successful", 401: "Unauthorized - invalid API key", 404: "Service not available"}
    )
    def post(self, user_id: str, tenant_id: str, payload: RequestInvokeModeration):
        try:
            return jsonable_encoder(
                PluginResponse(
                    data=application_services().plugin_bridge.models.invoke_moderation(
                        user_id=user_id,
                        tenant_id=tenant_id,
                        payload=payload,
                    )
                )
            )
        except Exception as e:
            return jsonable_encoder(PluginResponse(error=str(e)))


@inner_api_ns.route("/invoke/tool")
class PluginInvokeToolApi(Resource):
    @get_user_tenant
    @setup_required
    @plugin_inner_api_only
    @plugin_data(payload_type=RequestInvokeTool)
    @inner_api_ns.doc("plugin_invoke_tool")
    @inner_api_ns.doc(description="Invoke tools through plugin interface")
    @inner_api_ns.doc(
        responses={
            200: "Tool invocation successful (streaming response)",
            401: "Unauthorized - invalid API key",
            404: "Service not available",
        }
    )
    def post(self, user_id: str, tenant_id: str, payload: RequestInvokeTool):
        # Frame the response before committing, without retaining the transaction during streaming.
        with application_services().plugin_bridge.tools.invoke_tool(
            tenant_id=tenant_id,
            user_id=user_id,
            tool_type=payload.tool_type,
            provider=payload.provider,
            tool_name=payload.tool,
            tool_parameters=payload.tool_parameters,
            credential_id=payload.credential_id,
        ) as response:
            return plugin_stream(response)


@inner_api_ns.route("/invoke/parameter-extractor")
class PluginInvokeParameterExtractorNodeApi(Resource):
    @get_user_tenant
    @setup_required
    @plugin_inner_api_only
    @plugin_data(payload_type=RequestInvokeParameterExtractorNode)
    @inner_api_ns.doc("plugin_invoke_parameter_extractor")
    @inner_api_ns.doc(description="Invoke parameter extractor node through plugin interface")
    @inner_api_ns.doc(
        responses={
            200: "Parameter extraction successful",
            401: "Unauthorized - invalid API key",
            404: "Service not available",
        }
    )
    def post(self, user_id: str, tenant_id: str, payload: RequestInvokeParameterExtractorNode):
        try:
            return jsonable_encoder(
                PluginResponse(
                    data=application_services().plugin_bridge.nodes.invoke_parameter_extractor(
                        tenant_id=tenant_id,
                        user_id=user_id,
                        parameters=payload.parameters,
                        model_config=payload.model,
                        instruction=payload.instruction,
                        query=payload.query,
                    )
                )
            )
        except Exception as e:
            return jsonable_encoder(PluginResponse(error=str(e)))


@inner_api_ns.route("/invoke/question-classifier")
class PluginInvokeQuestionClassifierNodeApi(Resource):
    @get_user_tenant
    @setup_required
    @plugin_inner_api_only
    @plugin_data(payload_type=RequestInvokeQuestionClassifierNode)
    @inner_api_ns.doc("plugin_invoke_question_classifier")
    @inner_api_ns.doc(description="Invoke question classifier node through plugin interface")
    @inner_api_ns.doc(
        responses={
            200: "Question classification successful",
            401: "Unauthorized - invalid API key",
            404: "Service not available",
        }
    )
    def post(self, user_id: str, tenant_id: str, payload: RequestInvokeQuestionClassifierNode):
        try:
            return jsonable_encoder(
                PluginResponse(
                    data=application_services().plugin_bridge.nodes.invoke_question_classifier(
                        tenant_id=tenant_id,
                        user_id=user_id,
                        query=payload.query,
                        model_config=payload.model,
                        classes=payload.classes,
                        instruction=payload.instruction,
                    )
                )
            )
        except Exception as e:
            return jsonable_encoder(PluginResponse(error=str(e)))


@inner_api_ns.route("/invoke/app")
class PluginInvokeAppApi(Resource):
    @get_user_tenant
    @setup_required
    @plugin_inner_api_only
    @plugin_data(payload_type=RequestInvokeApp)
    @inner_api_ns.doc("plugin_invoke_app")
    @inner_api_ns.doc(description="Invoke application through plugin interface")
    @inner_api_ns.doc(
        responses={
            200: "App invocation successful (streaming response)",
            401: "Unauthorized - invalid API key",
            404: "Service not available",
        }
    )
    def post(self, user_id: str, tenant_id: str, payload: RequestInvokeApp):
        """Invoke an app after the invocation owner verifies tenant ownership before model work."""
        with application_services().plugin_bridge.apps.invoke_app(
            app_id=payload.app_id,
            user_id=user_id,
            tenant_id=tenant_id,
            conversation_id=payload.conversation_id,
            query=payload.query,
            stream=payload.response_mode == "streaming",
            inputs=payload.inputs,
            files=payload.files,
        ) as response:
            return plugin_stream(response)


@inner_api_ns.route("/invoke/encrypt")
class PluginInvokeEncryptApi(Resource):
    @get_user_tenant
    @setup_required
    @plugin_inner_api_only
    @plugin_data(payload_type=RequestInvokeEncrypt)
    @inner_api_ns.doc("plugin_invoke_encrypt")
    @inner_api_ns.doc(description="Encrypt or decrypt data through plugin interface")
    @inner_api_ns.doc(
        responses={
            200: "Encryption/decryption successful",
            401: "Unauthorized - invalid API key",
            404: "Service not available",
        }
    )
    def post(self, user_id: str, tenant_id: str, payload: RequestInvokeEncrypt):
        """
        encrypt or decrypt data
        """
        try:
            return PluginResponse(data=application_services().plugin_bridge.encrypt(tenant_id, payload)).model_dump()
        except Exception as e:
            return PluginResponse(error=str(e)).model_dump()


@inner_api_ns.route("/invoke/summary")
class PluginInvokeSummaryApi(Resource):
    @get_user_tenant
    @setup_required
    @plugin_inner_api_only
    @plugin_data(payload_type=RequestInvokeSummary)
    @inner_api_ns.doc("plugin_invoke_summary")
    @inner_api_ns.doc(description="Invoke summary functionality through plugin interface")
    @inner_api_ns.doc(
        responses={
            200: "Summary generation successful",
            401: "Unauthorized - invalid API key",
            404: "Service not available",
        }
    )
    def post(self, user_id: str, tenant_id: str, payload: RequestInvokeSummary):
        try:
            return PluginResponse(
                data={
                    "summary": application_services().plugin_bridge.models.invoke_summary(
                        user_id=user_id,
                        tenant_id=tenant_id,
                        payload=payload,
                    )
                }
            ).model_dump()
        except Exception as e:
            return PluginResponse(error=str(e)).model_dump()


@inner_api_ns.route("/upload/file/request")
class PluginUploadFileRequestApi(Resource):
    @get_user_tenant
    @setup_required
    @plugin_inner_api_only
    @plugin_data(payload_type=RequestRequestUploadFile)
    @inner_api_ns.doc("plugin_upload_file_request")
    @inner_api_ns.doc(description="Request signed URL for file upload through plugin interface")
    @inner_api_ns.doc(
        responses={
            200: "Signed URL generated successfully",
            401: "Unauthorized - invalid API key",
            404: "Service not available",
        }
    )
    def post(self, user_id: str, tenant_id: str, payload: RequestRequestUploadFile):
        url = application_services().plugin_bridge.files.upload(tenant_id, user_id, payload)
        return PluginResponse(data={"url": url}).model_dump()


@inner_api_ns.route("/download/file/request")
class PluginDownloadFileRequestApi(Resource):
    @setup_required
    @plugin_inner_api_only
    @plugin_data(payload_type=RequestRequestDownloadFile)
    @inner_api_ns.doc("plugin_download_file_request")
    @inner_api_ns.doc(description="Request signed URL for file download through plugin interface")
    @inner_api_ns.doc(
        responses={
            200: "Signed URL generated successfully",
            401: "Unauthorized - invalid API key",
            404: "Service not available",
        }
    )
    def post(self, payload: RequestRequestDownloadFile):
        """Adapt a shared file request result to the Plugin backward contract.

        ``FileRequestService`` rebuilds the caller's ``FileAccessScope`` and
        resolves one origin-free signed URI. This controller binds that URI to
        the Plugin-selected external or internal files base URL, then returns
        the existing backward-invocation envelope.
        """
        result = application_services().plugin_bridge.files.download(payload)
        return PluginResponse(
            data={
                "filename": result.filename,
                "mime_type": result.mime_type,
                "size": result.size,
                "download_url": result.download_url,
            }
        ).model_dump()


@inner_api_ns.route("/fetch/app/info")
class PluginFetchAppInfoApi(Resource):
    @get_user_tenant
    @setup_required
    @plugin_inner_api_only
    @plugin_data(payload_type=RequestFetchAppInfo)
    @inner_api_ns.doc("plugin_fetch_app_info")
    @inner_api_ns.doc(description="Fetch application information through plugin interface")
    @inner_api_ns.doc(
        responses={
            200: "App information retrieved successfully",
            401: "Unauthorized - invalid API key",
            404: "Service not available",
        }
    )
    def post(self, user_id: str, tenant_id: str, payload: RequestFetchAppInfo):
        return PluginResponse(
            data=application_services().plugin_bridge.apps.fetch_app_info(payload.app_id, tenant_id)
        ).model_dump()
