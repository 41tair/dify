"""Shared knowledge values independent of persistence models."""

from enum import StrEnum


class ProcessRuleMode(StrEnum):
    """Dataset process-rule mode."""

    AUTOMATIC = "automatic"
    CUSTOM = "custom"
    HIERARCHICAL = "hierarchical"


class DocumentCreatedFrom(StrEnum):
    """Source of a document-creation request."""

    WEB = "web"
    API = "api"
    RAG_PIPELINE = "rag-pipeline"


class KnowledgeProviderFailure(StrEnum):
    UNINITIALIZED = "uninitialized"
    QUOTA = "quota"
    UNSUPPORTED = "unsupported"


class RerankMode(StrEnum):
    RERANKING_MODEL = "reranking_model"
    WEIGHTED_SCORE = "weighted_score"


class RetrievalMethod(StrEnum):
    SEMANTIC_SEARCH = "semantic_search"
    FULL_TEXT_SEARCH = "full_text_search"
    HYBRID_SEARCH = "hybrid_search"
    KEYWORD_SEARCH = "keyword_search"

    @staticmethod
    def is_support_semantic_search(retrieval_method: str) -> bool:
        return retrieval_method in {RetrievalMethod.SEMANTIC_SEARCH, RetrievalMethod.HYBRID_SEARCH}

    @staticmethod
    def is_support_fulltext_search(retrieval_method: str) -> bool:
        return retrieval_method in {RetrievalMethod.FULL_TEXT_SEARCH, RetrievalMethod.HYBRID_SEARCH}
