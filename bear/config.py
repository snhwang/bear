"""Configuration management for BEAR."""

from __future__ import annotations

import os
from enum import Enum

from pydantic import Field
from bear.compatibility import CompatibilityConfig, RESTORE_FIELDS


class EmbeddingBackend(str, Enum):
    """Available embedding backends."""

    NUMPY = "numpy"
    FAISS = "faiss"
    CHROMADB = "chromadb"
    PINECONE = "pinecone"
    BM25 = "bm25"
    ITR = "itr"


class LLMBackend(str, Enum):
    """Available LLM backends."""

    OLLAMA = "ollama"
    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    GEMINI = "gemini"
    LMSTUDIO = "lmstudio"


class Config(CompatibilityConfig):
    """Global configuration for BEAR pipeline."""

    embedding_model: str = "BAAI/bge-base-en-v1.5"
    embedding_backend: EmbeddingBackend = EmbeddingBackend.NUMPY
    embedding_dim: int = 768
    embedding_query_prefix: str = (
        "Represent this sentence for retrieving relevant documents: "
    )
    embedding_passage_prefix: str = ""
    embedding_device: str | None = None
    embedding_model_kwargs: dict = Field(default_factory=dict)
    embedding_tokenizer_kwargs: dict = Field(default_factory=dict)
    embedding_trust_remote_code: bool = False
    # When off, a named model that fails to load is an error, not hash embeddings.
    embedding_allow_hash_fallback: bool = False
    llm_backend: LLMBackend = LLMBackend.OPENAI
    llm_model: str = ""
    llm_base_url: str = ""
    llm_temperature: float = 0.7
    # When off, LLM.auto() raises instead of falling through to a cloud
    # provider (OpenAI, Anthropic, Gemini) it was not configured to use.
    llm_allow_cloud_fallback: bool = True
    default_top_k: int = 10
    default_threshold: float = 0.3
    mandatory_tags: list[str] = Field(default_factory=lambda: ["safety"])
    cache_embeddings: bool = True
    priority_weight: float = 0.3

    @classmethod
    def from_env(cls) -> Config:
        """Build config from environment variables."""
        kwargs: dict = {}
        prefix = "BEAR_"

        env_map = {
            "COMPATIBILITY_PROFILE": "compatibility_profile",
            "RETRIEVAL_POOL": "retrieval_pool",
            "EMBEDDING_MODEL": "embedding_model",
            "EMBEDDING_BACKEND": "embedding_backend",
            "EMBEDDING_DIM": "embedding_dim",
            "EMBEDDING_QUERY_PREFIX": "embedding_query_prefix",
            "EMBEDDING_PASSAGE_PREFIX": "embedding_passage_prefix",
            "EMBEDDING_ALLOW_HASH_FALLBACK": "embedding_allow_hash_fallback",
            "LLM_BACKEND": "llm_backend",
            "LLM_MODEL": "llm_model",
            "LLM_BASE_URL": "llm_base_url",
            "LLM_TEMPERATURE": "llm_temperature",
            "LLM_ALLOW_CLOUD_FALLBACK": "llm_allow_cloud_fallback",
            "DEFAULT_TOP_K": "default_top_k",
            "DEFAULT_THRESHOLD": "default_threshold",
            "MANDATORY_TAGS": "mandatory_tags",
            "CACHE_EMBEDDINGS": "cache_embeddings",
            "PRIORITY_WEIGHT": "priority_weight",
        }

        env_map.update({field.upper(): field for field in RESTORE_FIELDS})

        for env_suffix, field_name in env_map.items():
            value = os.environ.get(f"{prefix}{env_suffix}")
            if value is None:
                continue

            if field_name == "mandatory_tags":
                kwargs[field_name] = [t.strip() for t in value.split(",")]
            elif field_name in RESTORE_FIELDS or field_name in (
                "cache_embeddings",
                "embedding_allow_hash_fallback",
                "llm_allow_cloud_fallback",
            ):
                kwargs[field_name] = value.lower() in ("true", "1", "yes")
            elif field_name in ("default_top_k", "embedding_dim", "retrieval_pool"):
                kwargs[field_name] = int(value)
            elif field_name in (
                "default_threshold",
                "priority_weight",
                "llm_temperature",
            ):
                kwargs[field_name] = float(value)
            else:
                kwargs[field_name] = value

        return cls(**kwargs)
