from collections.abc import Mapping, Sequence
from typing import Any, ClassVar, Literal

from dify_trace_sdk.emitter import TraceScope
from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from constants import UUID_NIL
from context.connection_execution import ConnectionExecutionContext
from core.app.app_config.entities import EasyUIBasedAppConfig, WorkflowUIBasedAppConfig
from core.credit_usage import (
    CreditUsageAppType,
    CreditUsageAppTypeInput,
    CreditUsageCreatedBy,
    CreditUsageCreatedByInput,
    created_by_from_app_type,
    normalize_credit_usage_app_type,
    normalize_credit_usage_created_by,
)
from core.entities.provider_configuration import ProviderModelBundle
from graphon.file import File, FileUploadConfig
from graphon.model_runtime.entities.model_entities import AIModelEntity
from models.model import AppMode
from runtime_contracts.generation import InvokeFrom, UserFrom
from runtime_contracts.workflow_execution import ContainerNodeRun, WorkflowExecutionTiming

DIFY_RUN_CONTEXT_KEY = "_dify"


def get_credit_usage_app_type(app_mode: AppMode | str | None) -> CreditUsageAppType:
    """Return the top-level application type for an app mode."""
    if app_mode is None:
        return CreditUsageAppType.UNKNOWN

    try:
        normalized_app_mode = app_mode if isinstance(app_mode, AppMode) else AppMode.value_of(str(app_mode))
    except ValueError:
        return CreditUsageAppType.UNKNOWN

    app_mode_mapping = {
        AppMode.CHAT: CreditUsageAppType.CHATBOT,
        AppMode.ADVANCED_CHAT: CreditUsageAppType.CHATFLOW,
        AppMode.WORKFLOW: CreditUsageAppType.WORKFLOW,
        AppMode.AGENT_CHAT: CreditUsageAppType.AGENT,
        AppMode.AGENT: CreditUsageAppType.AGENT_V2,
        AppMode.COMPLETION: CreditUsageAppType.COMPLETION,
        AppMode.CHANNEL: CreditUsageAppType.CHANNEL,
        AppMode.RAG_PIPELINE: CreditUsageAppType.RAG_PIPELINE,
    }
    return app_mode_mapping.get(normalized_app_mode, CreditUsageAppType.UNKNOWN)


def get_credit_usage_created_by(app_mode: AppMode | str | None) -> CreditUsageCreatedBy:
    """Return the direct app feature for an app mode."""
    return created_by_from_app_type(get_credit_usage_app_type(app_mode))


class DifyRunContext(BaseModel):
    connection_context: ConnectionExecutionContext | None = None
    tenant_id: str
    app_id: str
    user_id: str
    user_from: UserFrom
    invoke_from: InvokeFrom
    app_type: CreditUsageAppType | None = None
    created_by: CreditUsageCreatedBy | None = None
    trace_session_id: str | None = None
    workflow_tool_invocation_id: str | None = None
    capture_agent_evaluation_trace: bool = False

    @field_validator("created_by", mode="before")
    @classmethod
    def normalize_created_by(cls, value: object) -> CreditUsageCreatedBy | None:
        if value is None:
            return None
        return normalize_credit_usage_created_by(value)

    @field_validator("app_type", mode="before")
    @classmethod
    def normalize_app_type(cls, value: object) -> CreditUsageAppType | None:
        if value is None:
            return None
        return normalize_credit_usage_app_type(value)


def build_dify_run_context(
    *,
    tenant_id: str,
    app_id: str,
    user_id: str,
    user_from: UserFrom,
    invoke_from: InvokeFrom,
    app_type: CreditUsageAppTypeInput = None,
    created_by: CreditUsageCreatedByInput = None,
    trace_session_id: str | None = None,
    capture_agent_evaluation_trace: bool = False,
    extra_context: Mapping[str, Any] | None = None,
    connection_context: ConnectionExecutionContext | None = None,
) -> dict[str, Any]:
    """
    Build graph run_context with the reserved Dify runtime payload.

    `extra_context` can carry user-defined context keys. The reserved `_dify`
    payload is always overwritten by this function to keep one canonical source.
    """
    run_context = dict(extra_context) if extra_context else {}
    run_context[DIFY_RUN_CONTEXT_KEY] = DifyRunContext(
        connection_context=connection_context,
        tenant_id=tenant_id,
        app_id=app_id,
        user_id=user_id,
        user_from=user_from,
        invoke_from=invoke_from,
        app_type=normalize_credit_usage_app_type(app_type) if app_type is not None else None,
        created_by=normalize_credit_usage_created_by(created_by) if created_by is not None else None,
        trace_session_id=trace_session_id,
        capture_agent_evaluation_trace=capture_agent_evaluation_trace,
    )
    return run_context


class ModelConfigWithCredentialsEntity(BaseModel):
    """
    Model Config With Credentials Entity.
    """

    provider: str
    model: str
    model_schema: AIModelEntity
    mode: str
    provider_model_bundle: ProviderModelBundle
    credentials: dict[str, Any] = Field(default_factory=dict)
    parameters: dict[str, Any] = Field(default_factory=dict)
    stop: list[str] = Field(default_factory=list)

    # pydantic configs
    model_config = ConfigDict(protected_namespaces=())


class AppGenerateEntity(BaseModel):
    """Admitted generation data and process-local tracing context."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    task_id: str

    # app config
    app_config: Any = None
    file_upload_config: FileUploadConfig | None = None

    inputs: Mapping[str, Any]
    files: Sequence[File]

    # Unique identifier of the user initiating the execution.
    # This corresponds to `Account.id` for platform users or `EndUser.id` for end users.
    #
    # Note: The `user_id` field does not indicate whether the user is a platform user or an end user.
    user_id: str

    # extras
    stream: bool
    invoke_from: InvokeFrom

    # invoke call depth
    call_depth: int = 0

    # extra parameters, like: auto_generate_conversation_name
    extras: dict[str, Any] = Field(default_factory=dict)

    # Process-local: a resumed execution creates its scope again.
    trace_scope: TraceScope | None = Field(default=None, exclude=True, repr=False)


class EasyUIBasedAppGenerateEntity(AppGenerateEntity):
    """
    Chat Application Generate Entity.
    """

    # app config
    app_config: EasyUIBasedAppConfig
    model_conf: ModelConfigWithCredentialsEntity

    query: str = ""

    # pydantic configs
    model_config = ConfigDict(protected_namespaces=())


class ConversationAppGenerateEntity(AppGenerateEntity):
    """
    Base entity for conversation-based app generation.
    """

    conversation_id: str | None = None
    is_new_conversation: bool = False
    parent_message_id: str | None = Field(
        default=None,
        description=(
            "Starting from v0.9.0, parent_message_id is used to support message regeneration for internal chat API."
            "For service API, we need to ensure its forward compatibility, "
            "so passing in the parent_message_id as request arg is not supported for now. "
            "It needs to be set to UUID_NIL so that the subsequent processing will treat it as legacy messages."
        ),
    )

    @field_validator("parent_message_id")
    @classmethod
    def validate_parent_message_id(cls, v, info: ValidationInfo):
        if info.data.get("invoke_from") == InvokeFrom.SERVICE_API and v != UUID_NIL:
            raise ValueError("parent_message_id should be UUID_NIL for service API")
        return v


class ChatAppGenerateEntity(ConversationAppGenerateEntity, EasyUIBasedAppGenerateEntity):
    """
    Chat Application Generate Entity.
    """

    pass


class CompletionAppGenerateEntity(EasyUIBasedAppGenerateEntity):
    """
    Completion Application Generate Entity.
    """

    pass


class AgentChatAppGenerateEntity(ConversationAppGenerateEntity, EasyUIBasedAppGenerateEntity):
    """
    Agent Chat Application Generate Entity.
    """

    pass


class AgentAppGenerateEntity(ChatAppGenerateEntity):
    """
    Agent App (new Agent app type) Generate Entity.

    Subclasses ``ChatAppGenerateEntity`` so it rides the exact same EasyUI chat
    pipeline (generator, task pipeline, message cycle) without widening every
    accepted-entity union. The answer is produced by the dify-agent backend
    rather than an in-process LLM call; ``model_conf`` is synthesized from the
    bound Agent Soul model so the chat task pipeline can persist usage.

    ``agent_config_version_kind`` selects which Agent config surface the
    backend should read from: immutable snapshot, shared draft, or per-user
    build draft.

    ``agent_session_scope_config_version_id`` identifies the draft or immutable
    config version whose Workspace Binding should be reused for this session.

    Uploaded files use the inherited ``files`` field. The Agent App runtime
    sends supported images directly to vision models and preserves the sandbox
    locator fallback for all other files.
    """

    agent_id: str
    agent_config_snapshot_id: str
    agent_config_version_kind: Literal["snapshot", "draft", "build_draft"] = "snapshot"
    agent_session_scope_config_version_id: str | None = None
    agent_llm_gateway_enabled: bool = False


class AdvancedChatAppGenerateEntity(ConversationAppGenerateEntity):
    """
    Advanced Chat Application Generate Entity.
    """

    connection_context: ConnectionExecutionContext | None = None

    # app config
    app_config: WorkflowUIBasedAppConfig = None  # type: ignore

    workflow_run_id: str | None = None
    workflow_execution_timing: WorkflowExecutionTiming = Field(
        default_factory=WorkflowExecutionTiming, exclude=True, repr=False
    )
    query: str

    # Absent for full runs. Debug runs populate only the selected container.
    single_iteration_run: ContainerNodeRun | None = None
    single_loop_run: ContainerNodeRun | None = None


class WorkflowAppGenerateEntity(AppGenerateEntity):
    """
    Workflow Application Generate Entity.
    """

    connection_context: ConnectionExecutionContext | None = None

    # app config
    app_config: WorkflowUIBasedAppConfig = None  # type: ignore
    # Every new execution supplies its actual role. Legacy snapshots are normalized when loaded.
    user_from: UserFrom
    workflow_execution_id: str
    workflow_execution_timing: WorkflowExecutionTiming = Field(
        default_factory=WorkflowExecutionTiming, exclude=True, repr=False
    )
    # Legacy synchronous Tool callers cannot resume a paused execution.
    allow_human_input: bool = True

    # Absent for full runs. Debug runs populate only the selected container.
    single_iteration_run: ContainerNodeRun | None = None
    single_loop_run: ContainerNodeRun | None = None


class RagPipelineGenerateEntity(WorkflowAppGenerateEntity):
    """RAG Pipeline Application Generate Entity."""

    # The dataset pipeline still constructs these records through its entity.
    SingleIterationRunEntity: ClassVar[type[ContainerNodeRun]] = ContainerNodeRun
    SingleLoopRunEntity: ClassVar[type[ContainerNodeRun]] = ContainerNodeRun

    # Older queue payloads have no evidence of interactive authorization.
    use_account_credentials: bool = False

    # pipeline config
    pipeline_config: WorkflowUIBasedAppConfig
    datasource_type: str
    datasource_info: Mapping[str, Any]
    dataset_id: str
    batch: str
    document_id: str | None = None
    original_document_id: str | None = None
    start_node_id: str | None = None
