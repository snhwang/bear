"""Vector persistence and cache identity."""

from __future__ import annotations
import hashlib
import logging
from pathlib import Path
import numpy as np

logger = logging.getLogger("bear.retriever")


class VectorCacheMixin:
    _EMBEDDING_FORMAT_VERSION = 2

    def _cache_key(self) -> str:
        """The cache file holding vectors for this model and text format.

        Keyed on the embedder in use and the format version only, never on
        which instructions are present: one text's vector does not depend on
        the rest of the corpus, so adding an instruction must not invalidate
        the others. The earlier key was a hash over every instruction id,
        which meant a corpus that grew while running re-embedded itself in
        full on every addition and left one file behind per corpus state.

        An embedder that names itself is asked, through ``model_id`` or
        ``model_name``, because a caller may supply its own and then
        ``Config.embedding_model`` describes a model that is not being used.
        Two applications sharing a ``cache_dir`` would then name the same
        file: at a different width the width guard catches it and re-embeds,
        but at the same width they would read each other's vectors with
        nothing to notice.

        An embedder that names nothing falls back to its class name together
        with the configured model, since that label is the only thing left
        that distinguishes two models behind one class. Bear's own
        :class:`Embedder` carries the configured model as its ``model_name``,
        so the default file keeps the name it already had and an existing
        cache stays valid.
        """
        slug = self._embedder_slug()
        for bad in ("/", "\\", ":"):
            slug = slug.replace(bad, "_")
        return f"embeddings_v{self._EMBEDDING_FORMAT_VERSION}_{slug}.npz"

    def _embedder_slug(self) -> str:
        """What identifies the vectors this retriever's embedder produces.

        Used by both the cache file's name and each text's key, because a
        vector belongs to whatever computed it. Two names for one idea is how
        this went wrong: the file was named for the configured model while the
        per-text key was salted with it as well, so a caller supplying its own
        embedder got a file named after a model it was not using, and every
        cached vector was discarded whenever that unrelated label changed.
        """
        named = getattr(self._embedder, "model_id", None) or getattr(
            self._embedder, "model_name", None
        )
        if named:
            return str(named)
        return f"{type(self._embedder).__name__}_{self._config.embedding_model}"

    def _vector_key(self, text: str) -> str:
        """Cache key for one text, under this embedder and format version.

        The embedder's identity is in the file name and in the key, so a hit
        can never serve a vector computed by a different embedder. It is the
        embedder's identity rather than the configured model's: a caller may
        supply its own embedder, and then the configured name describes a
        model that is not running. Salting this with that name meant every
        cached vector was discarded whenever an unrelated label changed, and
        two different embedders under one label would have read each other's.
        ``is_query`` is part of the key as well: a task-aware embedder encodes
        a passage and a query differently, and only passages are stored here.
        """
        payload = "\x00".join(
            (
                str(self._EMBEDDING_FORMAT_VERSION),
                self._embedder_slug(),
                "passage",
                text,
            )
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def flush_cache(self) -> int:
        """Write vectors held in memory to the cache file, and say how many.

        :meth:`add` keeps new vectors in memory rather than rewriting the
        store, because the store is one file holding every vector and
        rewriting it costs about as much as a full rebuild: measured at 0.68
        seconds against 0.73 for 13,000 vectors, which would dominate a run
        that adds continuously. So an application that adds calls this where
        it already saves its own state, and the two stay in step.

        :meth:`build_index` flushes on its own, so a caller that only ever
        builds needs nothing. Returns 0 when there is nothing to write.
        """
        if not self._pending_vectors or not self._cache_file:
            return 0
        written = len(self._pending_vectors)
        self._vector_store.update(self._pending_vectors)
        try:
            np.savez(self._cache_file, **self._vector_store)
        except OSError as exc:
            logger.warning(
                "Could not write embedding cache %s: %s", self._cache_file, exc
            )
            return 0
        self._pending_vectors = {}
        logger.info("Flushed %d vectors to %s", written, self._cache_file)
        return written

    def __del__(self) -> None:
        """Say so if vectors were never written, rather than losing them quietly.

        Deferring the write is what makes an add cheap, and the cost is that
        an application which never flushes keeps re-embedding the same texts
        on every run with nothing to show why. A silent loss of a cache is
        exactly the kind of fault that hides, so it announces itself.
        """
        try:
            pending = len(getattr(self, "_pending_vectors", ()) or ())
            if pending:
                logger.warning(
                    "%d embedded vectors were never written: call "
                    "flush_cache() where the application saves, or they are "
                    "re-embedded next run.",
                    pending,
                )
        except Exception:  # interpreter shutdown, nothing to be done
            pass

    def _embed_texts_cached(
        self,
        texts: list[str],
        store_dir: Path | None,
        persist: bool = True,
    ) -> np.ndarray:
        """Vectors for ``texts``, embedding only the ones not already cached.

        ``store_dir`` is the cache directory this build was given, or ``None``.
        It is a parameter rather than the retained ``_cache_dir`` so that a
        build is cached only when *this* call asks for it: a retriever handed a
        directory once and nothing later must not quietly keep using it.

        With *persist* false the new vectors stay in memory until
        :meth:`flush_cache`, which is what :meth:`add` does.

        With no directory this embeds everything, exactly as an uncached build
        always did. A corrupt or unreadable store logs and re-embeds rather than
        failing the build, since a cache is an optimisation.
        """
        if not (store_dir and self._config.cache_embeddings):
            logger.info("Embedding %d instructions...", len(texts))
            return self._embedder.embed(texts, is_query=False)

        cache_file = store_dir / self._cache_key()
        if cache_file != self._cache_file:
            # A different store than the one in memory, so start from it.
            self.flush_cache()
            self._cache_file = cache_file
            self._vector_store = {}
            self._loaded_cache = False
        if not self._loaded_cache:
            if cache_file.exists():
                try:
                    with np.load(cache_file) as data:
                        self._vector_store = {k: data[k] for k in data.files}
                    logger.info(
                        "Loaded %d cached vectors from %s",
                        len(self._vector_store),
                        cache_file,
                    )
                except (OSError, ValueError, EOFError) as exc:
                    logger.warning(
                        "Ignoring unreadable embedding cache %s: %s", cache_file, exc
                    )
                    self._vector_store = {}
            self._loaded_cache = True

        # Looked up in both rather than merged into one: merging copies every
        # vector reference on every call, which is O(corpus) per add.
        def cached(key):
            got = self._pending_vectors.get(key)
            return got if got is not None else self._vector_store.get(key)

        keys = [self._vector_key(t) for t in texts]
        # dict.fromkeys keeps first-seen order and drops duplicate texts, so a
        # repeated instruction text is embedded once.
        missing = [k for k in dict.fromkeys(keys) if cached(k) is None]
        if missing:
            wanted = {}
            for key, text in zip(keys, texts):
                wanted.setdefault(key, text)
            logger.info(
                "Embedding %d of %d instructions (%d cached)...",
                len(missing),
                len(texts),
                len(texts) - len(missing),
            )
            fresh = self._embedder.embed([wanted[k] for k in missing], is_query=False)
            for key, vector in zip(missing, fresh):
                self._pending_vectors[key] = vector
        else:
            logger.info("All %d instruction vectors came from the cache.", len(texts))

        vectors = [cached(k) for k in keys]
        widths = {v.shape[-1] for v in vectors}
        if len(widths) > 1:
            # A store that mixes widths cannot be stacked. Only reachable if a
            # file was hand-edited or two models shared one slug, so rebuild.
            logger.warning(
                "Embedding cache %s mixes vector widths %s, re-embedding.",
                cache_file,
                sorted(widths),
            )
            return self._embedder.embed(texts, is_query=False)
        embeddings = np.vstack(vectors)

        if missing and persist:
            self.flush_cache()
        return embeddings
