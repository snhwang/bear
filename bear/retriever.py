"""Retriever: embeds instructions, performs vector similarity search, filters by scope."""

from __future__ import annotations

import hashlib
import json
import logging
from weakref import WeakMethod
from pathlib import Path
from typing import Any, Callable

import numpy as np

from bear.audit import RetrievalTrace, _start, current_turn
from bear.backends.embeddings.base import EmbeddingBackendBase, MetadataFilter
from bear.backends.embeddings.numpy_backend import NumpyBackend
from bear.config import Config, EmbeddingBackend
from bear.embeddings import Embedder as Embedder
from bear.retrieval.index import IndexMixin
from bear.retrieval.cache import VectorCacheMixin
from bear.retrieval.relationships import RelationshipMixin
from bear.corpus import Corpus
from bear.item_digest import ItemDigest, canonical_json
from bear.logging import EventSubscriptions, RetrievalEvent, emit_event
from bear.models import Context, Instruction, InstructionType, ScoredInstruction
from bear.scope import passes_gate

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Backend registry — lets third-party backends register without patching.
# ---------------------------------------------------------------------------

BackendFactory = Callable[..., EmbeddingBackendBase]

_BACKEND_REGISTRY: dict[str, BackendFactory] = {}


def register_embedding_backend(
    key: str | EmbeddingBackend,
    factory: BackendFactory,
) -> None:
    """Register a backend factory for a given key.

    The *key* is the :class:`EmbeddingBackend` enum value (a string).
    *factory* is a callable ``(**kwargs) -> EmbeddingBackendBase``.

    Example — registering a hypothetical Pinecone backend::

        register_embedding_backend(
            "pinecone",
            lambda **kw: PineconeBackend(api_key=kw.get("api_key")),
        )
    """
    _BACKEND_REGISTRY[str(key.value if isinstance(key, EmbeddingBackend) else key)] = (
        factory
    )


def _make_faiss(**_kwargs) -> EmbeddingBackendBase:
    from bear.backends.embeddings.faiss_backend import FaissBackend

    return FaissBackend()


def _make_chromadb(**kwargs) -> EmbeddingBackendBase:
    from bear.backends.embeddings.chromadb_backend import ChromaDBBackend

    pd = kwargs.get("persist_directory")
    return ChromaDBBackend(persist_directory=str(pd) if pd else None)


def _make_bm25(**_kwargs) -> EmbeddingBackendBase:
    from bear.backends.embeddings.bm25_backend import BM25Backend

    return BM25Backend()


def _make_itr(**kwargs) -> EmbeddingBackendBase:
    from bear.backends.embeddings.itr_backend import ITRBackend

    return ITRBackend(
        dense_weight=kwargs.get("dense_weight", 0.7),
        sparse_weight=kwargs.get("sparse_weight", 0.3),
        embedding_model=kwargs.get("embedding_model", "BAAI/bge-base-en-v1.5"),
    )


# Register built-in backends (lazy imports preserved via helper functions)
register_embedding_backend(EmbeddingBackend.NUMPY, lambda **_kw: NumpyBackend())
register_embedding_backend(EmbeddingBackend.FAISS, _make_faiss)
register_embedding_backend(EmbeddingBackend.CHROMADB, _make_chromadb)
register_embedding_backend(EmbeddingBackend.BM25, _make_bm25)
register_embedding_backend(EmbeddingBackend.ITR, _make_itr)


def _get_embedding_backend(
    backend: EmbeddingBackend,
    persist_directory: str | Path | None = None,
) -> EmbeddingBackendBase:
    """Instantiate the appropriate embedding backend via the registry."""
    key = backend.value
    factory = _BACKEND_REGISTRY.get(key)
    if factory is None:
        raise ValueError(
            f"Unsupported embedding backend: {backend}. "
            f"Available: {list(_BACKEND_REGISTRY)}"
        )
    return factory(persist_directory=persist_directory)


# One function because there are four places that gate here, plus the tool
# gate in bear.gate, and a rule written five times is a rule that drifts. One
# copy here had already drifted, and it let `requires` pull in an instruction
# the context could not hold.
_passes_gate = passes_gate


def _selects(inst: Instruction, context: Context | None) -> bool:
    """Whether an instruction answers a query's selection.

    Selection is enforced here rather than left to the backend, so it means
    the same thing on every one of them. A backend's filter is an
    optimisation that must agree with this, and two of them do not on their
    own: a backend without metadata support ignores a filter entirely, and
    ChromaDB historically widened a filter that matched nothing. Neither can
    admit something this rejects, because this runs afterwards.

    ``select_all`` requires every tag and ``select_any`` at least one. A tag
    counts wherever the instruction carries it: ``tags``, ``scope.tags`` or
    ``scope.required_tags``. Required tags count because the useful narrowing
    in a store of held data is by owner, and an owner tag lives in
    ``required_tags`` since it is also a gate. Leaving them out made
    ``select_all=[owner_tag("rosa")]`` match nothing at all, silently, which
    is the most natural question anyone would ask of such a store.

    Gating and selecting stay different questions even though they can name
    the same tag. The gate asks what the instruction demands of the query;
    selection asks what the query demands of the instruction. One tag can
    answer both.

    A mandatory instruction is not subject to this. Mandatory means always
    included where admissible, which is a matter of policy rather than of
    what a query asked for, and the same reasoning keeps it exempt from the
    ``top_k`` cut. So a safety rule still reaches a prompt whose selection
    names something else entirely.

    Selection decides candidacy and not order, but not quite to the last bit.
    A narrowed query multiplies a smaller matrix, so float32 scores can differ
    from the unnarrowed ones in their final digits, measured at up to 1.5e-7
    over 13,275 items. Two scores within that of each other could swap, which
    none did across 120 real queries. Compare order, and round any score
    compared across a narrowing.
    """
    if context is None:
        return True
    if not (context.select_all or context.select_any):
        return True
    declared = {
        *(inst.tags or ()),
        *(inst.scope.tags or ()),
        *(inst.scope.required_tags or ()),
    }
    if context.select_all and not set(context.select_all) <= declared:
        return False
    if context.select_any and not (set(context.select_any) & declared):
        return False
    return True


def _index_version(instructions: list[Instruction]) -> str:
    """First 16 hex digits of a SHA-256 over the instructions' canonical JSON.

    Instructions are sorted by id, so the hash depends on content only, not
    on the order they were added.

    Items are left out, and covered by ``Retriever.item_version`` instead.
    The audit snapshots the whole instruction list once per ``index_version``,
    so an item set that advanced the version would write every item to the
    log again on the next retrieval. Empty when there is nothing but items,
    which keeps the audit from writing a snapshot at all.
    """
    dumps = sorted(
        (
            i.model_dump(mode="json")
            for i in instructions
            if i.type != InstructionType.ITEM
        ),
        key=lambda d: d["id"],
    )
    if not dumps:
        return ""
    return hashlib.sha256(canonical_json(dumps).encode("utf-8")).hexdigest()[:16]


class Retriever(IndexMixin, VectorCacheMixin, RelationshipMixin):
    """Retrieves behavioral instructions via vector similarity + scope filtering.

    Pipeline:
    1. Embed query with context
    2. Vector similarity search against instruction embeddings
    3. Filter by scope conditions
    4. Include mandatory instructions (safety constraints always included)
    5. Deduplicate and sort by priority
    6. Return top-k

    An admissible mandatory instruction (one tagged with a
    ``Config.mandatory_tags`` tag whose ``required_tags`` gate the context
    satisfies) is always returned. The top-k cut fills the remaining slots
    around it. Another instruction's ``supersedes`` or ``conflicts_with``
    can remove it only if that instruction is mandatory too.
    """

    def __init__(
        self,
        corpus: Corpus,
        backend: EmbeddingBackend = EmbeddingBackend.NUMPY,
        embedding_model: str = "BAAI/bge-base-en-v1.5",
        config: Config | None = None,
        persist_directory: str | Path | None = None,
        embedder: Any | None = None,
        label: str = "",
    ):
        """Retrieve over ``corpus``.

        ``embedder`` supplies vectors from somewhere other than the built-in
        :class:`Embedder`: a remote embedding service, a lexical stand-in, a
        fake in tests. Anything with ``embed(texts, is_query=False)`` and
        ``embed_single(text, is_query=False)`` returning numpy arrays will do.
        Without it the model named in the config is loaded in-process, as
        before.

        ``label`` names this retriever in audit records (see
        :mod:`bear.audit`), to tell apart several retrievers used in one turn.
        """
        self.corpus = corpus
        self._events = EventSubscriptions()
        self.label = label
        self._config = config or Config(
            embedding_backend=backend,
            embedding_model=embedding_model,
        )
        self._backend = _get_embedding_backend(
            self._config.embedding_backend,
            persist_directory=persist_directory,
        )
        if not self._config.restore_tie_order:
            # A bound callback would form retriever -> backend -> retriever,
            # delaying cleanup and emitting cache warnings in unrelated turns.
            ordering = WeakMethod(self._in_tie_order)

            def tie_order(rows):
                method = ordering()
                return method(rows) if method is not None else list(rows)

            self._backend.tie_order = tie_order
        # Suppress hash warning for backends that handle their own embeddings
        _suppress = self._config.embedding_backend in (
            EmbeddingBackend.BM25,
            EmbeddingBackend.ITR,
        )
        self._embedder = embedder or Embedder.from_config(
            self._config,
            _suppress_hash_warning=_suppress,
        )
        self._instruction_list: list[Instruction] = []
        # Rows carrying a mandatory tag, maintained rather than scanned. See
        # _mandatory_rows for why, and _note_mandatory for the maintenance.
        self._mandatory: set[int] = set()
        self._mandatory_for: tuple[str, ...] | None = None
        # Rows the backfill could ever return: every non-item, its first
        # test, in list order.
        self._injectable: set[int] = set()
        self._built = False
        self._cache_dir: Path | None = None
        # Set at build time: True if any instruction carries a hard gate.
        self._has_required_tags = False
        # Every tag any indexed instruction carries, for warning about a
        # selection that can never match. Selecting an undeclared tag is
        # almost always a mistake, and it returns nothing with no sign of why.
        self._declared_tags: set[str] = set()
        self._warned_unknown_select: set[str] = set()
        # The vector store, held in memory. add() leaves new vectors here
        # rather than rewriting the file, since the file holds every vector
        # and rewriting it costs about what a rebuild costs. flush_cache()
        # writes them, and build_index() flushes on its own.
        self._vector_store: dict[str, "np.ndarray"] = {}
        self._pending_vectors: dict[str, "np.ndarray"] = {}
        self._cache_file: Path | None = None
        self._loaded_cache = False
        # id to row in _instruction_list, so a reinforcement reaches one item
        # without a scan.
        self._row_of_id: dict[str, int] = {}
        # Items are versioned apart from instructions, incrementally. See
        # bear.item_digest and design/items.md.
        self._items = ItemDigest()
        # Item changes not yet written to an audit log. The audit records what
        # a turn did, and items change between turns, so the changes wait here
        # and the next audited retrieval carries them. Each is keyed by the
        # item_version it produced, so a replay can rebuild the set at any
        # version by applying them in order.
        self._item_deltas: list[dict] = []
        # None means stale: computed on next read. See index_version.
        self._index_version: str | None = ""

    def subscribe(
        self, handler: Callable[[RetrievalEvent], None]
    ) -> Callable[[], None]:
        """Observe this retriever; the returned function unsubscribes once or more."""
        return self._events.subscribe(handler)

    ALL = -1
    """``top_k=Retriever.ALL`` means every row that passes the filters.

    A sentinel rather than a number, because a count is the wrong thing to
    pass once a corpus holds data. ``top_k=len(corpus)`` reaches tens of
    thousands, and a backend's cost can follow ``top_k`` even when the filter
    already narrowed the candidates: FAISS allocates results of that size and
    ChromaDB's ``n_results`` may be capped. With the sentinel no backend is
    told a size at all.
    """

    @property
    def item_version(self) -> str:
        """Version of the item set, advancing with each add, remove or
        reinforce, and empty while there are no items.

        Separate from :attr:`index_version` because the two are maintained
        differently: instructions are few and hashed whole, items are many and
        hashed incrementally. Both carry SHA-256's strength, so a log holding
        both does not mix guarantees. See :class:`bear.item_digest.ItemDigest`.
        """
        return self._items.version

    @property
    def item_buckets(self) -> int:
        """Buckets the item digest currently uses.

        Part of ``item_version``'s definition, so a reader recomputing a
        recorded version needs the count the writer used. It doubles as the
        store grows, which is why it is read rather than assumed.
        """
        return self._items.buckets

    @property
    def size(self) -> int:
        """How many instructions are indexed.

        For callers that want the count without reaching into the corpus, and
        for the ones that used ``len(retriever.corpus)`` to mean everything.
        """
        return len(self._instruction_list)

    @property
    def index_version(self) -> str:
        """Hash of the indexed instructions, set by :meth:`build_index`.

        Changes whenever any indexed instruction changes, including a new
        text under an existing id. Empty until the index is built.

        Computed when read rather than when the index changes. It is a
        SHA-256 over the canonical JSON of every instruction, so computing it
        per mutation made an add cost about 90 ms at 8,000 instructions,
        swamping the 5 ms of embedding the new ones. Several adds between
        reads now cost one hash rather than one each.
        """
        if self._index_version is None:
            self._index_version = _index_version(self._instruction_list)
        return self._index_version

    @property
    def _is_bm25(self) -> bool:
        """True when the active backend is BM25 (sparse retrieval)."""
        from bear.backends.embeddings.bm25_backend import BM25Backend

        return isinstance(self._backend, BM25Backend)

    @property
    def _is_itr(self) -> bool:
        """True when the active backend is ITR (hybrid retrieval)."""
        from bear.backends.embeddings.itr_backend import ITRBackend

        return isinstance(self._backend, ITRBackend)

    def retrieve(
        self,
        query: str,
        context: Context | None = None,
        top_k: int | None = None,
        threshold: float | None = None,
    ) -> list[ScoredInstruction]:
        """Retrieve relevant behavioral instructions for a query + context.

        Args:
            query: The user's query or message.
            context: Current context (user role, task type, etc.).
            top_k: Maximum number of instructions to return.
            threshold: Minimum similarity score.

        Returns:
            List of ScoredInstruction sorted by final_score descending.

        Inside an open :mod:`bear.audit` turn, the call is recorded with
        every candidate left out and the reason.
        """
        turn = current_turn()
        if turn is None:
            return self._retrieve(query, context, top_k, threshold, None)
        started = _start()
        trace = RetrievalTrace()
        result = self._retrieve(query, context, top_k, threshold, trace)
        turn._record_retrieval(self, query, trace, result, started)
        return result

    def retrieve_with_trace(
        self,
        query: str,
        context: Context | None = None,
        top_k: int | None = None,
        threshold: float | None = None,
    ) -> tuple[list[ScoredInstruction], RetrievalTrace]:
        """:meth:`retrieve`, and why each candidate was admitted or left out.

        Returns the same results :meth:`retrieve` would, with a
        :class:`~bear.audit.RetrievalTrace` that names how each candidate came
        in and the reason for each one left out, the pool the search ranked,
        and any mandatory instruction kept without a prerequisite. Inside an
        open audit turn the retrieval is recorded too, as :meth:`retrieve`
        records it.
        """
        turn = current_turn()
        started = _start()
        trace = RetrievalTrace()
        result = self._retrieve(query, context, top_k, threshold, trace)
        if turn is not None:
            turn._record_retrieval(self, query, trace, result, started)
        return result, trace

    def _retrieve(
        self,
        query: str,
        context: Context | None,
        top_k: int | None,
        threshold: float | None,
        trace: RetrievalTrace | None,
    ) -> list[ScoredInstruction]:
        if not self._built:
            raise RuntimeError("Index not built. Call build_index() first.")

        if context is None:
            context = Context()

        # Cross-cycle refinement: prefer refined_query if set
        if context.refined_query:
            query = context.refined_query

        # Inject query into context for trigger_pattern matching
        context = context.model_copy(update={"query": query})

        # ALL means every row that passes, so no backend is told a size.
        want_all = top_k == self.ALL
        top_k = (
            n_all
            if (n_all := len(self._instruction_list)) and want_all
            else (top_k or self._config.default_top_k)
        )
        threshold = (
            threshold if threshold is not None else self._config.default_threshold
        )
        priority_weight = self._config.priority_weight

        if trace is not None:
            trace.effective_query = query
            trace.context = context
            trace.top_k = top_k
            trace.threshold = threshold

        if not self._instruction_list:
            return []

        # Step 1: Build query text
        query_text = self._query_text(query, context)

        # Step 2: Search (BM25, ITR, or dense)
        #
        # When a hard gate (required_tags) is active for this query, the scope
        # filter in Step 3 prunes the candidate pool.  With the default top_k*3
        # over-fetch, admissible items that rank just outside that window fall
        # through to the backfill in Step 3.5. That once scored them at
        # priority alone, so on large corpora they displaced genuinely-similar
        # matches. It now scores them at similarity 0, which understates how
        # close they are.  Widen the over-fetch to the full corpus
        # when gated so the admissible set is ranked by real similarity; the
        # backfill then becomes a no-op (every admissible item is already
        # scored or was set aside by the threshold, which the backfill skips).
        # Non-gated queries are unaffected.
        n = len(self._instruction_list)
        gated = (
            self._has_required_tags and context is not None and bool(context.all_tags)
        )
        narrowed = not self._config.historical_retrieval and bool(
            context.select_all
            or context.select_any
            or (context.now is not None and context.min_salience is not None)
        )
        # An ungated search pools the most similar instructions whose gate
        # passes. Where the corpus gates anything, it searches everything and
        # Step 3 stops after that many pass, so instructions the gate rejects
        # never take a place in the pool.
        pool_cap: int | None = None
        if gated or want_all or narrowed:
            overfetch_k = n
        else:
            overfetch_k = min(n, self._pool(top_k, 3))
            if self._has_required_tags and not self._config.restore_ungated_pool:
                overfetch_k, pool_cap = n, overfetch_k
        if trace is not None:
            trace.pool = pool_cap if pool_cap is not None else overfetch_k
            trace.gated = gated

        if self._is_bm25:
            raw_results = self._search_bm25(query_text, overfetch_k)
        elif self._is_itr:
            from bear.backends.embeddings.itr_backend import ITRBackend

            assert isinstance(self._backend, ITRBackend)
            raw_results = self._backend.search_itr(query_text, overfetch_k)
        else:
            query_embedding = self._embedder.embed_single(query_text, is_query=True)
            metadata_filter = self._build_metadata_filter(context)
            if self._backend.supports_metadata_filtering and metadata_filter:
                # Backend applies the gate itself and returns admissible items
                # ranked by similarity; top_k*2 covers the requested top_k.
                # Overfetch the whole corpus when gated, as the unfiltered
                # path does. The filter narrows by selection across every
                # holder, and the gate then drops the other holders' rows
                # afterwards, so a window of top_k*2 selected rows can leave
                # far fewer than top_k once gated, and nothing refills it:
                # the injection scan skips items by design. Measured on a
                # real store, one holder got 1 result where 5 were due.
                search_k = (
                    n
                    if (want_all or gated or narrowed)
                    else min(n, self._pool(top_k, 2))
                )
                pool_cap = None  # the backend's filter already applied the gate
                if trace is not None:
                    trace.pool = search_k
                raw_results = self._backend.search_with_filter(
                    query_embedding,
                    search_k,
                    metadata_filter=metadata_filter,
                )
            else:
                raw_results = self._backend.search(query_embedding, overfetch_k)

        # Step 3: Score, filter by scope, and collect
        scored: list[ScoredInstruction] = []
        seen_ids: set[str] = set()
        # What the threshold set aside. The backfill in Step 3.5 must not put
        # it back, or the threshold never filters a gated instruction.
        below_threshold: set[str] = set()

        # Faded salience per row, in one array operation rather than a lookup
        # into Instruction metadata per candidate. None when nothing fades.
        salience_of = None
        if context is not None and context.now is not None:
            column = getattr(self._backend, "salience_at", None)
            if column is not None:
                values = column(context.now, context.half_life, context.recent)
                if values is not None:
                    salience_of = lambda row: float(values[row])  # noqa: E731

        def item_salience(row, inst):
            if (
                context.now is None
                or inst.type != InstructionType.ITEM
                or self._is_mandatory(inst)
            ):
                return 1.0
            if salience_of is not None:
                return salience_of(row)
            if self._config.historical_retrieval:
                return 1.0
            from bear.items import effective_salience

            half_life = inst.metadata.get("half_life")
            if half_life is None:
                half_life = context.half_life
            return effective_salience(
                inst,
                context.now,
                float("inf") if half_life is None else half_life,
                recent=context.recent,
            )

        for idx, similarity in raw_results:
            inst = self._instruction_list[idx]
            if inst.id in seen_ids:
                continue

            # Hard gate: required_tags must ALL be present regardless of
            # similarity score.  Other scope fields remain soft (high
            # similarity can still include instructions whose optional
            # tags don't match).
            if not _passes_gate(inst, context):
                if trace is not None:
                    trace.exclude(inst.id, "gate", similarity)
                continue
            if pool_cap is not None:
                if pool_cap == 0:
                    break
                pool_cap -= 1

            # Selection, which a query demands of what it retrieves. Beside
            # the gate rather than inside it: the gate is what an instruction
            # demands of a query, and the two are different questions.
            if not _selects(inst, context):
                if trace is not None:
                    trace.exclude(inst.id, "select", similarity)
                continue

            salience = item_salience(idx, inst)
            if (
                context.now is not None
                and context.min_salience is not None
                and inst.type == InstructionType.ITEM
                and not self._is_mandatory(inst)
                and (not self._config.historical_retrieval or salience_of is not None)
                and salience < context.min_salience
            ):
                if trace is not None:
                    trace.exclude(inst.id, "salience", similarity)
                continue

            scope_match = inst.scope.matches(context)
            if similarity < threshold and not scope_match:
                below_threshold.add(inst.id)
                if trace is not None:
                    trace.exclude(inst.id, "threshold", similarity)
                continue

            seen_ids.add(inst.id)
            if trace is not None:
                trace.admit(inst.id, "search")

            # Final score combines similarity with priority
            priority_normalized = inst.priority / 100.0
            final_score = (
                1 - priority_weight
            ) * similarity + priority_weight * priority_normalized
            # An item's score is scaled by how salient it still is, so a
            # faded memory sinks while similarity still leads. Items only:
            # an instruction carries no salience, and nothing should fade a
            # mandatory one, which is scored at priority/100 below and
            # exempted from the top_k cut.
            final_score *= salience

            scored.append(
                ScoredInstruction(
                    instruction=inst,
                    similarity=similarity,
                    scope_match=scope_match,
                    final_score=final_score,
                )
            )

        # Step 3.5: Add back what passes but the search did not return
        # (analogous to mandatory injection). A gated query, or one for ALL,
        # ranks every instruction that passes, so on the dense path this adds
        # nothing, as Step 2's comment says. An ungated one ranks a pool, and
        # what is outside it was not missed. What the search did return and
        # the threshold set aside was not missed either, so it stays out,
        # unless the config restores the old behavior to reproduce earlier
        # runs.
        skip = set() if self._config.restore_below_threshold else below_threshold
        # Skipped where it provably cannot return anything: if the search
        # returned every row then every gate-passing instruction was already
        # scored or set aside by the threshold, and skip holds the set-aside
        # ones. The scan re-checks the gate and selection itself, so those
        # exclusions stand. Measured at 86,944 items it was 7% of a query
        # spent finding nothing. With restore_below_threshold on, skip is
        # empty and the scan does have work, so it runs.
        if len(raw_results) >= n and not self._config.restore_below_threshold:
            required_matches: list[ScoredInstruction] = []
        else:
            required_matches = self._backfill_unreturned(
                context,
                seen_ids,
                skip,
                threshold,
                priority_weight,
                trace,
                ranks_all=gated or want_all,
            )
        scored.extend(required_matches)

        # Step 4: Add mandatory instructions (e.g., safety) that aren't already included
        mandatory = self._get_mandatory_instructions(context, seen_ids, trace)
        scored.extend(mandatory)

        if trace is not None:
            for s in required_matches:
                trace.admit(
                    s.id,
                    "required_tags"
                    if s.instruction.scope.required_tags
                    else "backfill",
                )
            for s in mandatory:
                trace.admit(s.id, "mandatory")

        # Step 5: Handle instruction relationships
        scored, required_only = self._resolve_relationships(scored, trace, context)

        # Step 6: Sort by final_score descending, then by priority, then by
        # id, as resolution orders them, so exact ties rank the same on every
        # machine rather than in whatever order the backend returned them.
        if self._config.restore_tie_order:
            scored.sort(key=lambda s: (s.final_score, s.priority), reverse=True)
        else:
            scored.sort(key=lambda s: (-s.final_score, -s.priority, s.id))

        # Step 7: Return top-k, with mandatory instructions exempt from the cut
        result = self._top_k_keeping_mandatory(scored, top_k, required_only)
        # Mark them, so the composer keeps them too.
        for s in result:
            s.mandatory = self._is_mandatory(s.instruction)
        if trace is not None:
            kept = {s.id for s in result}
            for s in scored:
                if s.id not in kept:
                    # One that was in only for a dependent the cut removed is
                    # out because nothing kept requires it, not for its rank.
                    trace.exclude(
                        s.id,
                        "unrequired" if s.id in required_only else "top_k",
                        s.similarity,
                    )

        # Emit retrieval event for observability / evolution hooks
        event = RetrievalEvent(
            query=query,
            instructions=result,
            metadata={
                "context_tags": context.tags if context else [],
                "context_gate_tags": context.gate_tags if context else [],
                "threshold": threshold,
                "top_k": top_k,
            },
        )
        self._events.emit(event)
        emit_event(event)

        return result

    async def retrieve_with_refinement(
        self,
        query: str,
        context: Context | None = None,
        top_k: int | None = None,
        threshold: float | None = None,
        llm: Any = None,
    ) -> list[ScoredInstruction]:
        """Retrieve with LLM-assisted query refinement on low-quality results.

        Performs a standard retrieve first. If the top result's final_score
        falls below *threshold* and an *llm* is provided, the LLM rephrases
        the query to better match behavioral instructions and retrieval is
        retried once.

        Args:
            query: The user's query or message.
            context: Current context (user role, task type, etc.).
            top_k: Maximum number of instructions to return.
            threshold: Minimum similarity score (also used as quality gate).
            llm: An LLM instance with an async ``generate()`` method.

        Returns:
            List of ScoredInstruction sorted by final_score descending.
        """
        threshold = (
            threshold if threshold is not None else self._config.default_threshold
        )

        results = self.retrieve(query, context, top_k, threshold)

        if llm is None or not results:
            return results

        # If the best result is below threshold, refine and retry
        if results[0].final_score < threshold:
            try:
                refined = await llm.generate(
                    system=(
                        "You are a query reformulator. Rephrase the user's "
                        "message to better match behavioral instruction topics "
                        "like personality, mood, relationships, reactions, "
                        "or domain knowledge. Return only the rephrased query."
                    ),
                    user=query,
                    temperature=0.3,
                    max_tokens=100,
                )
                refined_query = refined.content.strip()
                if refined_query and refined_query != query:
                    logger.info("Query refined: %r -> %r", query, refined_query)
                    results = self.retrieve(refined_query, context, top_k, threshold)
            except Exception as e:
                logger.warning("Query refinement failed: %s", e)

        return results

    def _restores_dropped_rows(self) -> bool:
        """Whether rows a search does not return are treated as before 0.4.2.

        ``Config.restore_dropped_rows`` says so, and so do the two older
        backfill switches, since every run made before them was made before
        this too.
        """
        return (
            self._config.restore_dropped_rows
            or self._config.restore_flat_backfill
            or self._config.restore_below_threshold
        )

    def _search_bm25(self, query_text: str, k: int) -> list[tuple[int, float]]:
        """BM25's ranking of the corpus, cut to ``k`` rows like any search.

        BM25 scores 0 a row that shares no term with the query and returns no
        such row. Here it is a row of similarity 0 like any other, ranked
        after every row that shares a term, so the pool and the admission
        rule treat it as a dense search would treat its least similar rows.
        BM25 gives exact ties often, and they are ordered by priority and
        then id, rather than however the numpy build ordered them, so a query
        ranks the same on every machine. ``Config.restore_dropped_rows`` and
        ``Config.restore_tie_order`` bring back each old behavior.
        """
        from bear.backends.embeddings.bm25_backend import BM25Backend

        assert isinstance(self._backend, BM25Backend)
        every = not self._restores_dropped_rows()
        canonical = not self._config.restore_tie_order
        if not (every or canonical):
            return self._backend.search_bm25(query_text, k)
        insts = self._instruction_list
        n = len(insts)
        # Every row that shares a term, so no tie at the cut is decided by
        # the backend's own selection.
        hits = self._backend.search_bm25(query_text, n)
        if canonical:
            hits.sort(key=lambda h: (-h[1], -insts[h[0]].priority, insts[h[0]].id))
        if every and len(hits) < k:
            returned = {row for row, _ in hits}
            rest = [row for row in range(n) if row not in returned]
            if canonical:
                rest = self._in_tie_order(rest)
            hits.extend((row, 0.0) for row in rest[: k - len(hits)])
        return hits[:k]

    def _in_tie_order(self, rows: list[int]) -> list[int]:
        """Rows of equal similarity in the order they rank: priority
        descending, then id, as resolution orders them. Equal similarity and
        priority give an equal final score, so the final sort keeps this."""
        insts = self._instruction_list
        return sorted(rows, key=lambda row: (-insts[row].priority, insts[row].id))

    def _backfill_unreturned(
        self,
        context: Context,
        already_seen: set[str],
        skip: set[str] | frozenset[str] = frozenset(),
        threshold: float | None = None,
        priority_weight: float | None = None,
        trace: RetrievalTrace | None = None,
        ranks_all: bool = True,
    ) -> list[ScoredInstruction]:
        """Add the instructions that pass but that the search did not return.

        ``ranks_all`` says the query ranks every instruction that passes, as a
        gated one or one for ALL does. Such a query over-fetches the whole
        corpus (Step 2), so the dense path leaves nothing out and the scan
        adds nothing there. It can still add an instruction where a search
        drops rows itself, as BM25 does with a zero score. An ungated query
        ranks a pool of the most similar, and what is outside it was not
        missed, so without ``ranks_all`` the scan adds nothing.

        A row the search did not return matched nothing in the query, so it
        is treated as a row of similarity 0 and meets Step 3's rule. It is
        admitted only where its scope matches or ``threshold`` is at most 0,
        and it scores ``priority_weight * priority / 100``. With
        ``Config.restore_flat_backfill`` on, or ``restore_below_threshold``,
        it is admitted whatever the threshold at ``priority / 100``, which
        outranks every matched instruction scoring less, as before the fix.
        A mandatory one is left to Step 4, which adds it at ``priority / 100``
        as the old backfill did, since a mandatory instruction is exempt from
        the cut and its score only orders the result.

        With ``Config.restore_dropped_rows`` on, or either switch above, it
        adds only instructions with required_tags, and only when the context
        has tags, as before it covered every instruction. BM25 now returns
        every row itself (:meth:`_search_bm25`), so with that switch off no
        backend in bear leaves anything here for the scan to add. It remains
        so the rule holds whatever a backend returns.

        ``skip`` holds what the search returned and the threshold set aside.
        Those were not missed, and are left out. With
        ``Config.restore_below_threshold`` on, ``skip`` is empty and the scan
        puts them back, as it did before the threshold fix.
        """
        if threshold is None:
            threshold = self._config.default_threshold
        if priority_weight is None:
            priority_weight = self._config.priority_weight
        flat = (
            self._config.restore_flat_backfill or self._config.restore_below_threshold
        )
        required_only = self._restores_dropped_rows()
        if required_only:
            if not context or not context.all_tags:
                return []
        elif not ranks_all:
            return []
        results: list[ScoredInstruction] = []

        for row in sorted(self._injectable_rows()):
            inst = self._instruction_list[row]
            if inst.id in already_seen or inst.id in skip:
                continue
            # An item is never injected. The scan exists so an instruction
            # that passes is not missed where the search left it out, and
            # an item's gate is its facet and its owner, which a question
            # about what an agent holds carries. So every item that agent owns
            # would be injected at a flat score on every query, ignoring
            # similarity and selection alike, and a large held corpus would
            # swamp the ranking and cost a full scan. An item is found by
            # similarity within the selection, or not at all.
            if inst.type == InstructionType.ITEM:
                continue
            if required_only and not inst.scope.required_tags:
                continue
            if not flat and self._is_mandatory(inst):
                continue
            if not _selects(inst, context):
                continue
            if _passes_gate(inst, context):
                scope_match = inst.scope.matches(context)
                priority_normalized = inst.priority / 100.0
                if flat:
                    final_score = priority_normalized
                elif 0.0 < threshold and not scope_match:
                    if trace is not None:
                        trace.exclude(inst.id, "threshold", 0.0)
                    continue
                else:
                    final_score = priority_weight * priority_normalized
                results.append(
                    ScoredInstruction(
                        instruction=inst,
                        similarity=0.0,
                        scope_match=scope_match,
                        final_score=final_score,
                    )
                )
                already_seen.add(inst.id)

        return results

    def _get_mandatory_instructions(
        self,
        context: Context,
        already_seen: set[str],
        trace: RetrievalTrace | None = None,
    ) -> list[ScoredInstruction]:
        """Get instructions with mandatory tags that must always be included."""
        if not self._config.mandatory_tags:
            return []

        results = []
        # Only the rows that carry a mandatory tag, in list order so the
        # result is the same as the scan's. The scan also gate-checked every
        # other instruction and did nothing with the outcome, since both the
        # trace and the result below are guarded by _is_mandatory.
        for row in sorted(self._mandatory_rows()):
            inst = self._instruction_list[row]
            if inst.id in already_seen:
                continue

            # A hard gate holds here too: mandatory means "always include
            # where admissible", not "include for every agent". Without this,
            # an agent-scoped instruction that happens to carry a mandatory
            # tag is injected into every other agent's prompt.
            if not _passes_gate(inst, context):
                # Recorded, since "why did the safety rule not apply?" is
                # the question an audit most needs to answer.
                if trace is not None:
                    trace.exclude(inst.id, "gate")
                continue

            # Every row here carries a mandatory tag by construction, so the
            # second _is_mandatory check the scan needed is gone.
            priority_normalized = inst.priority / 100.0
            results.append(
                ScoredInstruction(
                    instruction=inst,
                    similarity=0.0,
                    scope_match=inst.scope.matches(context),
                    final_score=priority_normalized,
                )
            )
            already_seen.add(inst.id)

        return results

    def _mandatory_rows(self) -> set[int]:
        """The rows carrying a mandatory tag.

        _get_mandatory_instructions used to iterate the whole corpus on every
        query. Measured at 86,944 items it was 86% of a query's time, 869,440
        gate checks for ten queries, and it found nothing, because the
        mandatory set is a handful of instructions however large the corpus.

        Membership is a property of an instruction's tags, so it changes only
        when the instruction list does, and it is maintained there. Recomputed
        in full only when the configured tags change, which a caller may do
        after the index was built.
        """
        self._build_row_sets()
        return self._mandatory

    def _injectable_rows(self) -> set[int]:
        """The rows the backfill could ever return.

        Its first test is that the instruction is not an item, since an item
        is never injected. That is a property of the instruction, so the
        candidates are maintained here rather than rediscovered by walking
        the corpus on every query. Measured at 86,944 items, that walk was 58%
        of a query once the mandatory scan was gone, and it returned nothing.
        """
        self._build_row_sets()
        return self._injectable

    def _is_mandatory(self, inst: Instruction) -> bool:
        """True if ``inst`` carries one of the configured mandatory tags."""
        mandatory_tags = self._config.mandatory_tags
        if not mandatory_tags:
            return False
        return bool((set(inst.tags) | set(inst.scope.tags)) & set(mandatory_tags))

    def _pool(self, top_k: int, ratio: int) -> int:
        """How many candidates an ungated search ranks, for a cut of ``top_k``.

        ``ratio`` is 3 for a plain search and 2 for a metadata-filtered one,
        whose results are already selected. The pool is a fixed base (by
        default three times ``default_top_k``, scaled by ``ratio / 3``), or
        ``top_k`` when that is larger. It does not grow with ``top_k`` below
        the base, so every cut up to it is a prefix of one ranking.
        """
        if self._config.restore_pool_by_k:
            return top_k * ratio
        base = self._config.retrieval_pool or self._config.default_top_k * 3
        return max(base * ratio // 3, top_k)

    def _build_metadata_filter(self, context: Context) -> MetadataFilter | None:
        """Build a backend-agnostic :class:`MetadataFilter` from the context.

        Returns *None* when no useful filter can be constructed. Each backend
        translates the filter into its own native DSL.

        Only ``select_all`` and ``select_any`` reach it. ``tags`` used to, as
        ``tags_any``, which made the soft ranking channel a hard prefilter on
        whichever backends could filter, so the same query over the same
        corpus returned different candidates depending on the backend. That
        was intended once, and the test asserting it did not check that
        anything was narrowed. Selection is the explicit way to say it now, so
        the implicit form is gone: context tags rank, gate tags gate, select
        tags select.
        """
        fading = context.min_salience is not None and context.now is not None
        if not (context.select_all or context.select_any or fading):
            return None
        self._warn_unknown_select(context)
        return MetadataFilter(
            tags_any=list(context.select_any),
            tags_all=list(context.select_all),
            min_salience=context.min_salience,
            now=context.now,
            half_life=context.half_life,
            recent=context.recent,
            protected_tags=(
                []
                if self._config.historical_retrieval
                else list(self._config.mandatory_tags)
            ),
        )

    def _warn_unknown_select(self, context: Context) -> None:
        """Warn once about a select tag no indexed instruction carries.

        Such a selection matches nothing and says nothing about why, which is
        how a narrowing by owner went unnoticed while returning empty on every
        query. Not an error: a corpus may legitimately hold nothing of a kind
        yet, and refusing would make a query fail where it should simply find
        nothing.
        """
        for tag in (*context.select_all, *context.select_any):
            if tag in self._declared_tags or tag in self._warned_unknown_select:
                continue
            self._warned_unknown_select.add(tag)
            logger.warning(
                "Selection %r matches no indexed instruction: no tag, scope "
                "tag or required tag declares it, so this query can only "
                "return nothing.",
                tag,
            )

    def _instruction_text(self, inst: Instruction) -> str:
        """Create structured text to embed for an instruction.

        Serializes the full instruction schema — type, priority, scope
        fields, and tags — so the embedding captures both *what* the
        instruction says and *when* it applies.
        """
        # An item is data, so it is embedded as its content alone. Its
        # descriptive tags select it and its required tags gate it, and
        # neither should move its ranking, which is the reasoning behind
        # Context.gate_tags applied to the instruction side. See bear.items.
        if inst.type == InstructionType.ITEM:
            return inst.content

        header_parts: list[str] = []
        header_parts.append(f"[{inst.type.value.upper()}]")
        header_parts.append(f"[priority:{inst.priority}]")

        if inst.scope.user_roles:
            header_parts.append(f"[roles:{','.join(inst.scope.user_roles)}]")
        if inst.scope.domains:
            header_parts.append(f"[domains:{','.join(inst.scope.domains)}]")
        if inst.scope.task_types:
            header_parts.append(f"[tasks:{','.join(inst.scope.task_types)}]")
        if inst.scope.session_phase:
            header_parts.append(f"[phase:{','.join(inst.scope.session_phase)}]")
        if inst.tags:
            header_parts.append(f"[tags:{','.join(inst.tags)}]")
        if inst.scope.tags:
            header_parts.append(f"[scope_tags:{','.join(inst.scope.tags)}]")

        return " ".join(header_parts) + "\n" + inst.content

    def _query_text(self, query: str, context: Context) -> str:
        """Create structured text to embed for a query + context.

        Mirrors the instruction format so that queries and instructions
        occupy the same region of the embedding space when they match.
        """
        header_parts: list[str] = []
        if context.user_role:
            header_parts.append(f"[role:{context.user_role}]")
        if context.domain:
            header_parts.append(f"[domain:{context.domain}]")
        if context.task_type:
            header_parts.append(f"[task:{context.task_type}]")
        if context.session_phase:
            header_parts.append(f"[phase:{context.session_phase}]")
        if context.tags:
            header_parts.append(f"[tags:{','.join(context.tags)}]")

        header = " ".join(header_parts)
        if header:
            return header + "\n" + query
        return query
