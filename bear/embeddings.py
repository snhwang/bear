"""Embedding model loading and per-query vector caching."""

from __future__ import annotations
import hashlib
import logging
from collections import OrderedDict
from typing import Any
import numpy as np
from bear.config import Config

logger = logging.getLogger("bear.retriever")


class Embedder:
    """Generates text embeddings using a pluggable model.

    Supports four embedding modes (auto-detected in order):

    1. **OpenAI** — Cloud API via the ``openai`` package.  Triggered when
       ``model_name`` starts with ``openai:`` (e.g. ``openai:text-embedding-3-small``).
       Requires ``OPENAI_API_KEY`` in the environment.  Good fit for
       CPU-only deployments (e.g. Replit) where local inference is slow.
    2. **MLX** — Apple-Silicon-native inference via ``mlx-embeddings``.
       Used automatically when the model name contains ``mlx`` and the
       ``mlx_embeddings`` package is installed.  Fastest on Mac.
    3. **sentence-transformers** — PyTorch-based inference.  Works on
       any platform with ``sentence-transformers`` installed.
    4. **hash** — Deterministic character-n-gram embedding (no
       semantics).  Used only when ``model_name="hash"`` is set
       explicitly, or when ``allow_hash_fallback=True`` and the named
       model cannot be loaded.

    A named model that fails to load raises :class:`RuntimeError` by
    default. Falling back to hash embeddings silently would leave
    retrieval running with arbitrary ranking and nothing but a log line
    to show for it.

    For models that support instruction prefixes (e.g. BGE), pass
    ``query_prefix`` and ``passage_prefix`` to prepend role-specific
    instructions before embedding.
    """

    def __init__(
        self,
        model_name: str = "BAAI/bge-base-en-v1.5",
        dim: int = 768,
        query_prefix: str = "",
        passage_prefix: str = "",
        device: str | None = None,
        model_kwargs: dict | None = None,
        tokenizer_kwargs: dict | None = None,
        trust_remote_code: bool = False,
        allow_hash_fallback: bool = False,
        query_cache: int = 512,
        _suppress_hash_warning: bool = False,
    ):
        self.model_name = model_name
        self.dim = dim
        self.query_prefix = query_prefix
        self.passage_prefix = passage_prefix
        self.device = device
        self.model_kwargs = model_kwargs or {}
        self.tokenizer_kwargs = tokenizer_kwargs or {}
        self.trust_remote_code = trust_remote_code
        self.allow_hash_fallback = allow_hash_fallback
        self._model: Any = None
        self._tokenizer: Any = None
        self._mode: str = "hash"  # "openai" | "mlx" | "sentence_transformers" | "hash"
        self._openai_model: str = ""
        self._loaded = False
        # Embedding one text is a pure function of the text, the model and
        # the prefix, so a repeated query can be answered from memory. Only
        # embed_single caches: that is the query path, and a document batch
        # already has the on-disk cache in _embed_texts_cached. Measured on
        # BAAI/bge-base-en-v1.5 on a CPU, one query embedding is 8.3 ms, and
        # a simulation that describes situations from a small template set
        # pays it on every decision. Set to 0 to switch it off.
        self._query_cache_size = int(query_cache)
        self._query_cache: "OrderedDict[tuple, np.ndarray]" = OrderedDict()
        # Counted, because a cache nobody can measure is a cache nobody can
        # size. The behavioral-genetics session cannot infer the hit rate
        # from its logs, which keep the trigger and the markers but not the
        # query text, so without these the only instrument is wall clock.
        self._query_cache_hits = 0
        self._query_cache_misses = 0
        # Eagerly resolve mode for explicit hash requests; defer real model loading
        if model_name == "hash":
            self._mode = "hash"
            self._loaded = True
            if not _suppress_hash_warning:
                logger.warning(
                    "Hash embeddings selected. Similarity scores are based on character "
                    "n-gram overlap and carry no semantic signal — retrieval ranking is "
                    "effectively arbitrary. Use a sentence-transformers model (e.g. "
                    "'BAAI/bge-base-en-v1.5') for meaningful semantic retrieval."
                )

    @classmethod
    def from_config(cls, config: Config, **overrides: Any) -> Embedder:
        """Build an embedder from the embedding fields of ``config``."""
        kwargs: dict[str, Any] = dict(
            model_name=config.embedding_model,
            dim=config.embedding_dim,
            query_prefix=config.embedding_query_prefix,
            passage_prefix=config.embedding_passage_prefix,
            device=config.embedding_device,
            model_kwargs=config.embedding_model_kwargs,
            tokenizer_kwargs=config.embedding_tokenizer_kwargs,
            trust_remote_code=config.embedding_trust_remote_code,
            allow_hash_fallback=config.embedding_allow_hash_fallback,
        )
        kwargs.update(overrides)
        return cls(**kwargs)

    @property
    def _is_mlx_model(self) -> bool:
        """True when the model name looks like an MLX-community model."""
        return "mlx" in self.model_name.lower()

    @property
    def _is_openai_model(self) -> bool:
        """True when the model name carries the ``openai:`` provider prefix."""
        return self.model_name.lower().startswith("openai:")

    def _ensure_loaded(self) -> None:
        """Lazily load the embedding model on first use."""
        if self._loaded:
            return
        self._loaded = True

        # OpenAI cloud API — requested explicitly via ``openai:`` prefix.
        # Fail hard if unavailable so the user isn't silently downgraded.
        if self._is_openai_model:
            self._load_openai()
            return

        # Try MLX first for MLX-tagged models
        if self._is_mlx_model:
            if self._try_load_mlx():
                return

        # Try sentence-transformers
        if self._try_load_sentence_transformers():
            return

        if not self.allow_hash_fallback:
            # Leave the embedder unloaded, so a later call retries the model
            # rather than quietly running on hash embeddings.
            self._loaded = False
            raise RuntimeError(
                f"Could not load embedding model {self.model_name!r} (see the "
                "log for the cause). Install sentence-transformers "
                "(pip install 'bear[embeddings]') and check the model name and "
                "network access, or use the BM25 backend, which needs no model. "
                "To run on hash embeddings "
                "instead, which carry no semantic signal, pass "
                "model_name='hash', or allow the fallback with "
                "allow_hash_fallback=True (BEAR_EMBEDDING_ALLOW_HASH_FALLBACK=1)."
            )
        logger.warning(
            "Could not load embedding model %s. Falling back to hash "
            "embeddings, so retrieval ranking carries no semantic signal.",
            self.model_name,
        )
        self._mode = "hash"

    def _load_openai(self) -> None:
        """Initialize the OpenAI embeddings client. Raises on missing deps / key."""
        try:
            from openai import OpenAI
        except ImportError as exc:
            raise RuntimeError(
                "OpenAI embeddings requested ('openai:' prefix) but the 'openai' "
                "package is not installed. Install with: pip install openai"
            ) from exc
        import os

        if not os.environ.get("OPENAI_API_KEY"):
            raise RuntimeError(
                "OpenAI embeddings requested but OPENAI_API_KEY is not set."
            )
        self._openai_model = self.model_name.split(":", 1)[1]
        self._model = OpenAI()
        logger.info("Loading OpenAI embedding model: %s ...", self._openai_model)
        test = self._embed_openai(["test"])
        self.dim = test.shape[1]
        self._mode = "openai"
        logger.info("Loaded OpenAI model: %s (dim=%d)", self._openai_model, self.dim)

    def _try_load_mlx(self) -> bool:
        """Attempt to load the model via mlx-embeddings.  Returns True on success."""
        try:
            from mlx_embeddings.utils import load as mlx_load

            logger.info("Loading MLX embedding model: %s ...", self.model_name)
            self._model, self._tokenizer = mlx_load(self.model_name)
            self._mode = "mlx"
            # Probe dim with a single test embedding
            test_emb = self._embed_mlx(["test"])
            self.dim = test_emb.shape[1]
            logger.info("Loaded MLX model: %s (dim=%d)", self.model_name, self.dim)
            return True
        except ImportError:
            logger.info("mlx-embeddings not installed, trying sentence-transformers.")
        except Exception as exc:
            logger.info(
                "MLX load failed for %s (%s), trying sentence-transformers.",
                self.model_name,
                exc,
            )
        return False

    def _try_load_sentence_transformers(self) -> bool:
        """Attempt to load the model via sentence-transformers.  Returns True on success."""
        try:
            from sentence_transformers import SentenceTransformer

            device_str = f" (device={self.device})" if self.device else ""
            logger.info(
                "Loading sentence-transformers model: %s%s ...",
                self.model_name,
                device_str,
            )
            kwargs: dict[str, Any] = {}
            if self.device:
                kwargs["device"] = self.device
            if self.trust_remote_code:
                kwargs["trust_remote_code"] = True
            if self.model_kwargs:
                kwargs["model_kwargs"] = self.model_kwargs
            if self.tokenizer_kwargs:
                kwargs["tokenizer_kwargs"] = self.tokenizer_kwargs
            self._model = SentenceTransformer(self.model_name, **kwargs)
            self._mode = "sentence_transformers"
            test = self._model.encode(["test"])
            self.dim = test.shape[1]
            logger.info(
                "Loaded sentence-transformers model: %s (dim=%d)",
                self.model_name,
                self.dim,
            )
            return True
        except ImportError:
            logger.info(
                "sentence-transformers not installed (pip install 'bear[embeddings]')."
            )
        except Exception as exc:
            logger.warning("Could not load model %s (%s).", self.model_name, exc)
        return False

    def embed(self, texts: list[str], is_query: bool = False) -> np.ndarray:
        """Embed a list of texts into vectors.

        Args:
            texts: Texts to embed.
            is_query: If True, apply query_prefix; otherwise apply passage_prefix.
        """
        self._ensure_loaded()
        prefix = self.query_prefix if is_query else self.passage_prefix
        # OpenAI models don't use BGE-style instruction prefixes — skip them.
        if prefix and self._mode in ("sentence_transformers", "mlx"):
            texts = [prefix + t for t in texts]
        if self._mode == "openai":
            return self._embed_openai(texts)
        elif self._mode == "mlx":
            return self._embed_mlx(texts)
        elif self._mode == "sentence_transformers":
            # Batch encode to avoid OOM on large corpora with big models
            batch_size = 32 if len(texts) > 64 else len(texts)
            return self._model.encode(
                texts,
                convert_to_numpy=True,
                batch_size=batch_size,
                show_progress_bar=len(texts) > 100,
            ).astype(np.float32)
        else:
            return self._hash_embed(texts)

    def _embed_openai(self, texts: list[str]) -> np.ndarray:
        """Embed texts via the OpenAI embeddings API.

        Empty strings are rejected by the API, so they are replaced with a
        single space (matches behavior of other backends which never error
        on empty input).
        """
        safe = [t if t else " " for t in texts]
        # OpenAI caps at 2048 inputs per request; chunk defensively.
        batch_size = 256
        vecs: list[list[float]] = []
        for i in range(0, len(safe), batch_size):
            chunk = safe[i : i + batch_size]
            resp = self._model.embeddings.create(model=self._openai_model, input=chunk)
            vecs.extend(item.embedding for item in resp.data)
        return np.array(vecs, dtype=np.float32)

    def _embed_mlx(self, texts: list[str]) -> np.ndarray:
        """Embed texts using the MLX backend."""
        import mlx.core as mx

        encoded = [self._tokenizer.encode(t) for t in texts]
        max_len = max(len(e) for e in encoded)
        padded = [e + [0] * (max_len - len(e)) for e in encoded]
        attention_mask = [[1] * len(e) + [0] * (max_len - len(e)) for e in encoded]

        outputs = self._model(
            input_ids=mx.array(padded),
            attention_mask=mx.array(attention_mask),
        )
        return np.array(outputs.text_embeds, dtype=np.float32)

    def embed_single(self, text: str, is_query: bool = False) -> np.ndarray:
        """Embed a single text, from the cache where it has been seen before.

        The key carries the mode as well as the text and whether it is a
        query, because the same words embed differently as a query and as a
        passage wherever a prefix applies, and differently again if the model
        failed to load and the hash fallback took over. A cache keyed on the
        text alone would hand back the wrong vector in both cases.

        The returned array is a copy. A caller that modified it in place
        would otherwise corrupt every later answer for that text, and the
        copy costs microseconds against milliseconds of inference.
        """
        if self._query_cache_size <= 0:
            return self.embed([text], is_query=is_query)[0]

        # Before building the key, so the mode is resolved rather than the
        # "hash" it is initialised to.
        self._ensure_loaded()
        key = (text, is_query, self._mode)
        hit = self._query_cache.get(key)
        if hit is None:
            self._query_cache_misses += 1
            hit = self.embed([text], is_query=is_query)[0]
            self._query_cache[key] = hit
            while len(self._query_cache) > self._query_cache_size:
                self._query_cache.popitem(last=False)
        else:
            self._query_cache_hits += 1
            self._query_cache.move_to_end(key)  # least recent evicts
        return hit.copy()

    def query_cache_stats(self) -> dict:
        """What the query cache has done, and how full it is.

        ``hits`` and ``misses`` count calls to :meth:`embed_single` since this
        embedder was made, ``size`` is how many distinct keys are held and
        ``capacity`` what it will hold before evicting. ``hit_rate`` is None
        until something has been asked for.

        Public because this is the only way to see whether the cache earns its
        place. A simulation whose queries carry live numbers has thousands of
        distinct texts and will mostly miss, where one drawing on a few fixed
        phrases will mostly hit, and the difference is invisible from the
        outside. Sizing it against wall clock instead would mean tuning a
        mechanism by a number that ten other things also move.
        """
        asked = self._query_cache_hits + self._query_cache_misses
        return {
            "hits": self._query_cache_hits,
            "misses": self._query_cache_misses,
            "size": len(self._query_cache),
            "capacity": self._query_cache_size,
            "hit_rate": (self._query_cache_hits / asked) if asked else None,
        }

    def _hash_embed(self, texts: list[str]) -> np.ndarray:
        """Deterministic hash-based embedding (for testing / no-dependency mode).

        Uses SHA-256 to create a pseudo-random but deterministic embedding.
        Produces reasonable cosine similarities for similar texts via shingling.
        """
        embeddings = []
        for text in texts:
            # Create shingles (character n-grams) for some similarity sensitivity
            text_lower = text.lower().strip()
            shingles = set()
            n = 3
            for i in range(len(text_lower) - n + 1):
                shingles.add(text_lower[i : i + n])

            # Hash each shingle and accumulate
            vec = np.zeros(self.dim, dtype=np.float32)
            for shingle in shingles:
                h = hashlib.sha256(shingle.encode()).digest()
                # Use hash bytes to set vector values
                for j in range(min(self.dim, len(h))):
                    vec[j % self.dim] += h[j] / 255.0 - 0.5

            # Also hash the full text for uniqueness
            full_hash = hashlib.sha256(text_lower.encode()).digest()
            for j in range(min(self.dim, len(full_hash))):
                vec[j] += (full_hash[j] / 255.0 - 0.5) * 0.5

            # Normalize
            norm = np.linalg.norm(vec)
            if norm > 0:
                vec /= norm
            embeddings.append(vec)

        return np.array(embeddings, dtype=np.float32)
