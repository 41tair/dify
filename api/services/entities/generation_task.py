"""Mutable per-invocation state used to accumulate output and persist message metadata."""

from collections.abc import Sequence

from pydantic import BaseModel, Field

from graphon.model_runtime.entities.llm_entities import LLMResult, LLMUsage
from services.knowledge.entities.citation import RetrievalSourceMetadata


class AnnotationReplyAccount(BaseModel):
    id: str
    name: str


class AnnotationReply(BaseModel):
    id: str
    account: AnnotationReplyAccount


class TaskStateMetadata(BaseModel):
    annotation_reply: AnnotationReply | None = None
    retriever_resources: Sequence[RetrievalSourceMetadata] = Field(default_factory=list)
    usage: LLMUsage | None = None
    reasoning: dict[str, str] = Field(default_factory=dict)
    """reasoning_content per LLM node id (separated mode), accumulated across iteration/loop
    passes for that node; persisted to message_metadata"""


class TaskState(BaseModel):
    """
    TaskState entity
    """

    metadata: TaskStateMetadata = Field(default_factory=TaskStateMetadata)


class EasyUITaskState(TaskState):
    """
    EasyUITaskState entity
    """

    llm_result: LLMResult


class WorkflowTaskState(TaskState):
    """
    WorkflowTaskState entity
    """

    answer: str = ""
    first_token_time: float | None = None
    last_token_time: float | None = None
    is_streaming_response: bool = False
