"""Caller identities and detached projections shared by message operations."""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Literal, NamedTuple, Protocol

from dify_agent.protocol.tool_call_limits import AgentToolActivity
from pydantic import JsonValue

from graphon.file import File


@dataclass(frozen=True, slots=True)
class MessageAccount:
    account_id: str


@dataclass(frozen=True, slots=True)
class MessageEndUser:
    """A normalized API caller; only Web admission opts into guest history transfers."""

    end_user_id: str
    is_web_app: bool = False


type MessageActor = MessageAccount | MessageEndUser


type MessageInputValue = JsonValue | File | list[File]


@dataclass(frozen=True, slots=True)
class MessageRating:
    rating: str | None


@dataclass(frozen=True, slots=True)
class MessageFileRecord:
    id: str
    filename: str | None
    type: str
    url: str | None
    mime_type: str | None
    size: int | None
    transfer_method: str
    belongs_to: str | None
    upload_file_id: str | None


@dataclass(frozen=True, slots=True)
class MessageFileReference:
    """Persisted reference; file metadata and URLs are resolved after the read."""

    id: str
    type: str
    transfer_method: str
    url: str | None
    upload_file_id: str | None
    belongs_to: str | None


@dataclass(frozen=True, slots=True)
class MessageFileProjection:
    inputs: dict[str, MessageInputValue]
    answer: str
    files: list[MessageFileRecord]


@dataclass(frozen=True, slots=True)
class MessageAgentThoughtRecord:
    id: str
    message_id: str
    message_chain_id: str | None
    position: int
    thought: str | None
    answer: str | None
    tool: str | None
    tool_labels: JsonValue
    tool_input: str | None
    created_at: datetime | None
    observation: str | None
    files: list[str]
    # Historical/legacy thoughts have no authoritative native tool activity.
    tool_activity: AgentToolActivity | None = None


@dataclass(frozen=True, slots=True)
class MessageRecord:
    id: str
    conversation_id: str
    parent_message_id: str | None
    inputs: dict[str, MessageInputValue]
    query: str
    answer: str
    feedback: MessageRating | None
    retriever_resources: list[dict[str, JsonValue]] | None
    created_at: datetime | None
    agent_thoughts: list[MessageAgentThoughtRecord]
    message_files: list[MessageFileRecord]
    message_tokens: int
    answer_tokens: int
    provider_response_latency: float
    total_price: Decimal | None
    currency: str | None
    status: str
    error: str | None
    metadata: JsonValue
    extra_contents: list[dict[str, JsonValue]] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class MessagePage[RecordT]:
    limit: int
    has_more: bool
    data: tuple[RecordT, ...]


@dataclass(frozen=True, slots=True)
class MessageSource[RecordT: MessageRecord]:
    """Database projection before file restoration and extra-content loading.

    The record retains stored JSON inputs and the original answer. Its
    message_files and extra_contents are filled by the shared query service.
    """

    record: RecordT
    files: tuple[MessageFileReference, ...]


@dataclass(frozen=True, slots=True)
class MessageAccountRecord:
    id: str
    name: str
    email: str


@dataclass(frozen=True, slots=True)
class ConsoleMessageFeedbackRecord:
    rating: str
    content: str | None
    from_source: str
    from_end_user_id: str | None
    from_account: MessageAccountRecord | None


@dataclass(frozen=True, slots=True)
class MessageAnnotationRecord:
    id: str
    question: str | None
    content: str
    account: MessageAccountRecord | None
    created_at: datetime | None


@dataclass(frozen=True, slots=True)
class MessageAnnotationHitRecord:
    id: str
    annotation_create_account: MessageAccountRecord | None
    created_at: datetime | None


@dataclass(frozen=True, slots=True, kw_only=True)
class ConsoleMessageRecord(MessageRecord):
    message: JsonValue
    from_source: str
    from_end_user_id: str | None
    from_account_id: str | None
    feedbacks: list[ConsoleMessageFeedbackRecord]
    workflow_run_id: str | None
    annotation: MessageAnnotationRecord | None
    annotation_hit_history: MessageAnnotationHitRecord | None


type SavedMessageActorRole = Literal["account", "end_user"]


@dataclass(frozen=True, slots=True)
class SavedMessageActor:
    id: str
    role: SavedMessageActorRole

    @classmethod
    def account(cls, account_id: str) -> "SavedMessageActor":
        return cls(id=account_id, role="account")

    @classmethod
    def end_user(cls, end_user_id: str) -> "SavedMessageActor":
        return cls(id=end_user_id, role="end_user")


class SavedMessageFeedback(NamedTuple):
    rating: str | None


class SavedMessageFileRecord(NamedTuple):
    id: str
    filename: str
    type: str
    url: str | None
    mime_type: str | None
    size: int | None
    transfer_method: str
    belongs_to: str | None
    upload_file_id: str | None


class SavedMessageRecord(NamedTuple):
    id: str
    inputs: dict[str, MessageInputValue]
    query: str
    answer: str
    message_files: list[SavedMessageFileRecord]
    user_feedback: SavedMessageFeedback | None
    created_at: datetime | None


class SavedMessagePage(NamedTuple):
    limit: int
    has_more: bool
    data: tuple[SavedMessageRecord, ...]


@dataclass(frozen=True, slots=True)
class MessageFeedbackRecord:
    id: str
    app_id: str
    conversation_id: str
    message_id: str
    rating: str
    content: str | None
    from_source: str
    from_end_user_id: str | None
    from_account_id: str | None
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class MoreLikeThisFile:
    """Persisted attachment reference, without metadata or content I/O.

    ``url`` is absent for local uploads; ``upload_file_id`` is absent for remote
    URLs and some historical tool files whose identifier is encoded in the URL.
    """

    id: str
    type: str
    transfer_method: str
    url: str | None
    upload_file_id: str | None


@dataclass(frozen=True, slots=True)
class MoreLikeThisSource:
    """Authorized source data detached from its database session.

    A null current feature configuration means the feature is disabled. A null
    historical model configuration id means the original configuration is no
    longer available, including when its conversation is missing or out of scope.
    """

    app_id: str
    tenant_id: str
    query: str
    inputs: dict[str, JsonValue]
    files: tuple[MoreLikeThisFile, ...]
    current_feature_config: str | None
    historical_model_config_id: str | None


class MoreLikeThisStream(Protocol):
    def __iter__(self) -> Iterator[str]: ...

    def __next__(self) -> str: ...

    def close(self) -> None: ...


type MoreLikeThisResponse = Mapping[str, object] | MoreLikeThisStream


type SuggestedQuestionsInvokeFrom = Literal["explore", "debugger", "web-app", "service-api"]


@dataclass(frozen=True, slots=True)
class SuggestedQuestionsContext:
    """An authorized message and its selected configuration, without ORM state."""

    app_id: str
    tenant_id: str
    app_mode: str
    message_id: str
    conversation_id: str
    actor: MessageActor
    invoke_from: SuggestedQuestionsInvokeFrom
    config: Mapping[str, object]
