"""Validated KnowledgeFS index requests, results and bounded backend failures."""

import hashlib
import json
from typing import Any, Literal, NotRequired, TypedDict

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, model_validator
from pydantic.json_schema import SkipJsonSchema

from services.knowledge_fs.search_ids import AuthorizedIds, Identifier


class VectorScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: Identifier
    knowledge_space_id: Identifier
    vector_space_id: str = Field(min_length=1, max_length=256)
    kind: Literal["dense", "visual", "graph-entity", "graph-relation"]
    dimension: int = Field(ge=1, le=16384)

    @property
    def collection_name(self) -> str:
        # TiDB-on-Qdrant accepts longer names on write/search but its point
        # deletion endpoint rejects names over 56 characters. Keep the full kind
        # and as much scope identity as fits (at least 104 bits for relations).
        prefix = f"knowledgefs_v1_{self.kind.replace('-', '_')}_"
        return f"{prefix}{self._identity_hash[: min(32, 56 - len(prefix))]}"

    @property
    def untyped_collection_name(self) -> str:
        """Pre-type names remain readable/deletable until their data is retired."""
        return f"knowledgefs_v1_{self._identity_hash[:40]}"

    @property
    def _identity_hash(self) -> str:
        identity = json.dumps(self.model_dump(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(identity.encode()).hexdigest()


class VectorPoint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: Identifier
    generation_id: Identifier
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    vector: list[FiniteFloat] = Field(min_length=1, max_length=16384)


class VectorRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation: Literal["upsert", "get", "search", "delete"]
    scope: VectorScope
    points: list[VectorPoint] = Field(default_factory=list, max_length=64)
    ids: AuthorizedIds = Field(default_factory=list)
    query_vector: list[FiniteFloat] = Field(default_factory=list, max_length=16384)
    limit: int = Field(default=10, ge=1, le=256)

    @model_validator(mode="after")
    def validate_operation(self) -> "VectorRequest":
        if self.operation == "upsert":
            if not self.points or self.ids or self.query_vector:
                raise ValueError("Upsert requires only points")
            if len({point.id for point in self.points}) != len(self.points):
                raise ValueError("Duplicate point IDs")
            for point in self.points:
                self._validate_vector(point.vector)
        else:
            if not self.ids or self.points or len(set(self.ids)) != len(self.ids):
                raise ValueError("A bounded set of unique point IDs is required")
            if self.operation == "search":
                self._validate_vector(self.query_vector)
            elif self.query_vector or (self.operation == "get" and len(self.ids) > 64):
                raise ValueError("Invalid vector read or delete")
        return self

    def _validate_vector(self, vector: list[float]) -> None:
        if len(vector) != self.scope.dimension or not any(vector) or max(map(abs, vector)) > 1e10:
            raise ValueError("Invalid vector dimension or magnitude")


class VectorStoreUnavailableError(Exception):
    """Safe error; must not include native exceptions containing backend secrets."""


class VectorCollectionPendingError(VectorStoreUnavailableError):
    """Another writer owns collection initialization; retry the same admitted batch."""


class VectorMatch(TypedDict):
    id: str
    score: float


class VectorResult(TypedDict):
    points: list[dict[str, Any]]
    matches: list[VectorMatch]
    match_batches: NotRequired[list[list[VectorMatch]]]


class TextMatch(TypedDict):
    """Unscored native text filters return only the authorized ID."""

    id: str
    score: NotRequired[float]


class TextResult(TypedDict):
    points: list[dict[str, Any]]
    matches: list[TextMatch]
    match_batches: NotRequired[list[list[TextMatch]]]


class TextScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    tenant_id: Identifier
    knowledge_space_id: Identifier
    index_version: str = Field(min_length=1, max_length=256)

    @property
    def collection_name(self) -> str:
        identity = json.dumps(self.model_dump(), sort_keys=True, separators=(",", ":"))
        return "knowledgefs_v1_fts_" + hashlib.sha256(identity.encode()).hexdigest()[:32]


class TextPoint(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: Identifier
    generation_id: Identifier
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    text: str = Field(min_length=1, max_length=1024 * 1024)

    @model_validator(mode="after")
    def validate_content(self) -> "TextPoint":
        if not self.text.strip() or len(self.text.encode()) > 1024 * 1024:
            raise ValueError("Invalid full-text content")
        if hashlib.sha256(self.text.encode()).hexdigest() != self.content_hash:
            raise ValueError("Full-text checksum mismatch")
        return self


class TextPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: Literal["upsert", "get", "search", "delete"]
    scope: TextScope
    # An old Dify bridge rejects this additional key before it can create a v2 index
    # with whitespace tokenization. Legacy indexes keep the original wire format.
    text_format: Literal["raw"] | SkipJsonSchema[None] = Field(
        default_factory=lambda: None,
        exclude_if=lambda value: value is None,
        description="Required for database-fts@2 and omitted for legacy indexes.",
    )
    points: list[TextPoint] = Field(default_factory=list, max_length=64)
    ids: AuthorizedIds = Field(default_factory=list)
    query: str = Field(
        default="",
        max_length=32_000,
        description="Up to 16,000 raw characters or 32,000 characters after legacy separator expansion.",
    )
    limit: int = Field(default=10, ge=1, le=256)

    @model_validator(mode="after")
    def validate_operation(self) -> "TextPayload":
        """Admit only bounded operations with a format matching the immutable index version."""
        if self.scope.index_version == "database-fts@2":
            if self.text_format != "raw":
                raise ValueError("Native text indexes require the raw text format")
            if len(self.query) > 16_000:
                raise ValueError("Native text search exceeds the query length limit")
        elif "text_format" in self.model_fields_set:
            raise ValueError("Legacy text indexes do not accept a text format")
        if self.operation == "upsert":
            if not self.points or self.ids or self.query or len({p.id for p in self.points}) != len(self.points):
                raise ValueError("Upsert requires unique text points only")
        else:
            if not self.ids or self.points or len(set(self.ids)) != len(self.ids):
                raise ValueError("A bounded set of unique authorized IDs is required")
            if self.operation == "search":
                if not self.query.strip():
                    raise ValueError("A search query is required")
            elif self.query or (self.operation == "get" and len(self.ids) > 64):
                raise ValueError("Invalid full-text read or delete")
        return self


class TextIndexPendingError(Exception):
    """The native index is being initialized; a bounded retry is safe."""


class IndexPendingError(Exception):
    """The selected index or tenant binding is still being provisioned."""


class IndexUnavailableError(Exception):
    """A provider failed without returning a complete result."""


class IndexQuotaExceededError(Exception):
    """Vector storage admission denied this batch."""


class IndexQuotaUnavailableError(Exception):
    """The vector storage admission decision is unavailable."""
