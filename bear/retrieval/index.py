"""Index construction, corpus mutation and item-delta bookkeeping."""

from __future__ import annotations
import logging
from pathlib import Path
from bear.models import Instruction, InstructionType

logger = logging.getLogger("bear.retriever")


class IndexMixin:
    def build_index(self, cache_dir: str | Path | None = None) -> None:
        """Embed all instructions and build the search index.

        Args:
            cache_dir: If provided, cache embeddings to this directory.
        """
        self._instruction_list = list(self.corpus)
        self._mandatory_for = None  # recomputed on next use
        self._row_of_id = {
            inst.id: row for row, inst in enumerate(self._instruction_list)
        }
        self._items.rebuild(self._instruction_list)
        # A build states the whole item set, so a replay can start from it
        # without anything earlier. Earlier deltas are kept rather than
        # discarded: a retrieval audited before this build was recorded at a
        # version those deltas describe, and dropping them would leave that
        # record unreplayable.
        if self._items.count:
            self._note_item_delta(
                "baseline",
                items=[
                    i.model_dump(mode="json")
                    for i in self._instruction_list
                    if i.type == InstructionType.ITEM
                ],
            )
        self._index_version = None
        self._has_required_tags = any(
            inst.scope.required_tags for inst in self._instruction_list
        )
        self._declared_tags = {
            t
            for inst in self._instruction_list
            for t in (*inst.tags, *inst.scope.tags, *inst.scope.required_tags)
        }
        self._warned_unknown_select = set()
        if not self._instruction_list:
            logger.warning("Corpus is empty, nothing to index.")
            self._backend.reset()
            self._index_version = ""
            self._built = True
            return

        # Prepare texts: combine content with type and tags for richer embeddings
        texts = [self._instruction_text(inst) for inst in self._instruction_list]

        # BM25 path: build inverted index from raw texts (no embeddings)
        if self._is_bm25:
            from bear.backends.embeddings.bm25_backend import BM25Backend

            assert isinstance(self._backend, BM25Backend)
            self._backend.build_bm25_index(texts)
            self._built = True
            logger.info(
                "BM25 index built with %d instructions.", len(self._instruction_list)
            )
            return

        # ITR path: build hybrid index from raw texts (ITR handles its own embeddings)
        if self._is_itr:
            from bear.backends.embeddings.itr_backend import ITRBackend

            assert isinstance(self._backend, ITRBackend)
            self._backend.build_itr_index(texts)
            self._built = True
            logger.info(
                "ITR hybrid index built with %d instructions.",
                len(self._instruction_list),
            )
            return

        # Dense path: compute embeddings, reusing any cached per text
        store_dir: Path | None = None
        if cache_dir and self._config.cache_embeddings:
            self._cache_dir = Path(cache_dir)
            self._cache_dir.mkdir(parents=True, exist_ok=True)
            store_dir = self._cache_dir
        embeddings = self._embed_texts_cached(texts, store_dir)

        if self._backend.supports_metadata_filtering:
            self._backend.build_index_with_metadata(embeddings, self._instruction_list)
        else:
            self._backend.build_index(embeddings)
        self._built = True
        logger.info("Index built with %d instructions.", len(self._instruction_list))

    def add(
        self,
        instructions: "Instruction | list[Instruction]",
        cache_dir: str | Path | None = None,
    ) -> None:
        """Index more instructions without rebuilding what is already indexed.

        Only the texts with no vector yet are embedded, through the same
        per-text cache :meth:`build_index` uses, and the corpus and the index
        are extended together.

        **The results equal a rebuild's exactly, and the cache is what makes
        that true rather than the arithmetic.** A vector is not a pure
        function of its text for a service embedder: what shares its batch
        moves it, by about 1e-3 in one measurement, which is enough to reorder
        a close pair. So this does not promise that re-embedding gives the
        same answer twice. It promises that nothing is re-embedded, because a
        vector computed once is cached by text and read back. With
        ``cache_embeddings`` off, or no ``cache_dir`` ever given, a service
        embedder holds only to a tolerance.

        A backend that cannot append is rebuilt instead
        (:attr:`~bear.backends.embeddings.base.EmbeddingBackendBase.supports_incremental`).
        The results are identical either way, for the same reason: no vector is
        recomputed. Only the cost differs. BM25 is rebuilt for a further
        reason, that its IDF is corpus-wide, so adding one document moves every
        other document's score and a correct add has to recompute it.
        """
        if isinstance(instructions, Instruction):
            instructions = [instructions]
        # Match Corpus.add's last-definition-wins behavior within a batch.
        instructions = list({i.id: i for i in instructions}.values())
        fresh = [i for i in instructions if self.corpus.get(i.id) is None]
        replacing = len(fresh) != len(instructions)
        for inst in instructions:
            self.corpus.add(inst)
        if not self._built:
            return
        if replacing:
            # A mixed update/add batch must refresh existing rows as well.
            self.build_index(cache_dir or self._cache_dir)
            return

        if not self._backend.supports_incremental or self._is_bm25 or self._is_itr:
            self.build_index(cache_dir or self._cache_dir)
            return

        store_dir = Path(cache_dir) if cache_dir else self._cache_dir
        if store_dir:
            store_dir.mkdir(parents=True, exist_ok=True)
        texts = [self._instruction_text(i) for i in fresh]
        embeddings = self._embed_texts_cached(texts, store_dir, persist=False)
        self._backend.add_rows(embeddings, fresh)
        if not self._items.count and any(i.type == InstructionType.ITEM for i in fresh):
            self._note_item_delta("baseline", items=[])
        before = self._items.buckets
        for offset, inst in enumerate(fresh):
            self._row_of_id[inst.id] = len(self._instruction_list) + offset
            self._items.set(inst)
        first_new = len(self._instruction_list)
        self._instruction_list.extend(fresh)
        # Incrementally, not by invalidating: an application that adds
        # constantly would otherwise recompute the whole set on the next
        # query and pay the scan this replaced.
        self._note_rows(range(first_new, len(self._instruction_list)))
        added = [
            i.model_dump(mode="json") for i in fresh if i.type == InstructionType.ITEM
        ]
        if added:
            # The whole item, not its id: a replay has to rebuild it to re-run
            # a retrieval against it.
            self._note_item_delta("add", items=added, reshard_from=before)
        self._has_required_tags = self._has_required_tags or any(
            i.scope.required_tags for i in fresh
        )
        self._declared_tags |= {
            t for i in fresh for t in (*i.tags, *i.scope.tags, *i.scope.required_tags)
        }
        self._index_version = None

    def _note_item_delta(
        self, kind: str, *, reshard_from: int | None = None, **body
    ) -> None:
        """Record one item change, keyed by the version it produced.

        A reshard is recorded too, because the bucket count is part of the
        version's definition: without it, a replay after a reshard would
        recompute with the wrong count and report a mismatch on a set it had
        rebuilt correctly.
        """
        delta = {
            "kind": kind,
            "item_version": self._items.version,
            "item_buckets": self._items.buckets,
            **body,
        }
        if reshard_from is not None and reshard_from != self._items.buckets:
            delta["resharded_from"] = reshard_from
        self._item_deltas.append(delta)

    def take_item_deltas(self) -> list[dict]:
        """Hand over the item changes recorded since the last call.

        Drained rather than copied, so a change is written to a log once. The
        audit calls it when it records a retrieval, since the audit records
        what a turn did and items change between turns.
        """
        deltas, self._item_deltas = self._item_deltas, []
        return deltas

    def reinforce(
        self,
        ids: "str | list[str]",
        now: float,
        *,
        boost: float = 0.0,
        cap: float = 1.0,
    ) -> int:
        """Record that these items were reinforced at *now*, and say how many.

        Metadata only, so nothing is re-embedded and nothing is rebuilt: the
        content is unchanged, which means the vector still stands, and the
        salience columns are rewritten in place. A reinforcement is the most
        frequent thing that happens to a large item store, and the only path a
        caller had before this, adding the reinforced copy back, rebuilt the
        whole index: 16 ms at 4,000 items and growing with the store, for what
        is a write to three numbers.

        *boost* raises the stored salience to no more than *cap*, and defaults
        to raising nothing, so a reinforcement moves recency alone unless
        asked. An id that is absent, or that names something which is not an
        item, is skipped. See :func:`bear.items.reinforce`, which this uses,
        so the two cannot drift.
        """
        from bear.items import reinforce as _reinforce

        updated = self._revise_items(
            ids, lambda inst: _reinforce(inst, now, boost=boost, cap=cap)
        )
        if updated:
            # Batched, since reinforcement is the most frequent change and one
            # record per tick keeps the log small. Never sampled: a sampled
            # log cannot be replayed exactly.
            self._note_item_delta(
                "reinforce",
                reinforced=[
                    {
                        "id": fresh.id,
                        "reinforced": fresh.metadata.get("reinforced"),
                        "salience": fresh.metadata.get("salience"),
                    }
                    for _, fresh in updated
                ],
            )
        return len(updated)

    def _revise_items(self, ids, transform):
        """Apply *transform* to each named item and write the result back.

        The one write path for every revision: the corpus, the built row, the
        item digest, the backend's salience columns and the index version.
        reinforce, adjust and set_importance all go through here, so they
        cannot drift in what they update or forget to update. Returns the
        (before, after) pairs, which the caller records.

        An id that is absent, or that names something which is not an item, is
        skipped rather than raising, as reinforce has always done.
        """
        from bear.items import is_item

        if isinstance(ids, str):
            ids = [ids]
        rows: list[int] = []
        updated: list[tuple[Instruction, Instruction]] = []
        for inst_id in ids:
            inst = self.corpus.get(inst_id)
            if inst is None or not is_item(inst):
                continue
            fresh = transform(inst)
            self.corpus.add(fresh)
            row = self._row_of_id.get(inst_id)
            if row is not None and self._built:
                self._instruction_list[row] = fresh
                # A revision changes metadata alone, so membership cannot
                # move. Updated anyway, so the invariant is not assumed.
                self._note_rows([row])
                rows.append(row)
            updated.append((inst, fresh))
        for _, fresh in updated:
            self._items.set(fresh)
        if rows:
            setter = getattr(self._backend, "update_salience", None)
            if setter is not None:
                setter(rows, [self._instruction_list[r] for r in rows])
        if updated:
            self._index_version = None
        return updated

    def adjust(
        self,
        ids,
        *,
        delta=None,
        scale=None,
        floor: float = 0.0,
        cap: float = 1.0,
        now: float | None = None,
    ) -> int:
        """Revise these items' salience, and say how many changed.

        A changed estimate rather than a new event, so the clock is left alone
        unless *now* is passed. See :func:`bear.items.adjust`, which this
        uses, so the two cannot drift, and which explains why *scale* is the
        right form for a judgement and *delta* for a correction.

        *ids* may be a mapping of id to value, for when the computed amount
        differs per item, which is the usual case when the amount comes from a
        statistic. The mapping's values are deltas or scales according to
        which keyword is given, and that keyword then carries no value itself.

        Metadata only, so nothing is re-embedded and the salience columns are
        rewritten in place.
        """
        from bear.items import adjust as _adjust

        per_id = None
        if isinstance(ids, dict):
            if (delta is None) == (scale is None):
                raise ValueError(
                    "a mapping needs exactly one of delta= and scale= to say "
                    "which it holds"
                )
            per_id, ids = dict(ids), list(ids)

        def transform(inst):
            d, s = delta, scale
            if per_id is not None:
                value = per_id[inst.id]
                d, s = (value, None) if delta is not None else (None, value)
            return _adjust(inst, delta=d, scale=s, floor=floor, cap=cap, now=now)

        updated = self._revise_items(ids, transform)
        if updated:
            self._note_revisions(updated)
        return len(updated)

    def set_importance(self, ids, importance: float | None = None) -> int:
        """Set these items' importance, and say how many changed.

        Importance is a floor on effective significance and does not decay, so
        this is how a memory that matters keeps mattering when it has not been
        mentioned for a year. *ids* may be a mapping of id to importance, for
        when it differs per item.

        See :func:`bear.items.set_importance`, which this uses, for why
        importance is set rather than nudged.
        """
        from bear.items import set_importance as _set

        per_id = None
        if isinstance(ids, dict):
            per_id, ids = dict(ids), list(ids)
        elif importance is None:
            raise ValueError("importance is required unless ids is a mapping")

        updated = self._revise_items(
            ids,
            lambda inst: _set(
                inst, per_id[inst.id] if per_id is not None else importance
            ),
        )
        if updated:
            self._note_revisions(updated)
        return len(updated)

    def rest(self, ids: "str | list[str]", now: float) -> int:
        """Put these items to rest at *now*, their goal met, and say how many.

        An item already at rest is skipped, so it keeps the time it first
        rested. See :func:`bear.items.rest`, which this uses, so the two
        cannot drift. Metadata only, so nothing is re-embedded.
        """
        from bear.items import rest as _rest, resting as _resting

        ids = [ids] if isinstance(ids, str) else list(ids)
        awake = [
            i
            for i in ids
            if self.corpus.get(i) is not None and _resting(self.corpus.get(i)) is None
        ]
        updated = self._revise_items(awake, lambda inst: _rest(inst, now))
        if updated:
            self._note_revisions(updated)
        return len(updated)

    def wake(self, ids: "str | list[str]", now: float, *, salience: float = 1.0) -> int:
        """Wake these resting items at *now*, back at *salience*, and say how
        many. An item not at rest is skipped, since waking is for what rests.
        See :func:`bear.items.wake`."""
        from bear.items import resting as _resting, wake as _wake

        ids = [ids] if isinstance(ids, str) else list(ids)
        asleep = [
            i
            for i in ids
            if self.corpus.get(i) is not None
            and _resting(self.corpus.get(i)) is not None
        ]
        updated = self._revise_items(
            asleep, lambda inst: _wake(inst, now, salience=salience)
        )
        if updated:
            self._note_revisions(updated)
        return len(updated)

    def resting(self) -> list[str]:
        """The ids of the items at rest, in corpus order."""
        from bear.items import is_item, resting as _resting

        return [
            i.id
            for i in self.corpus.instructions
            if is_item(i) and _resting(i) is not None
        ]

    def _note_revisions(self, updated) -> None:
        """Record a revision in the item delta log.

        One kind for every revision that is not a reinforcement, carrying the
        value before as well as after. Replay needs only the after. The before
        is what makes the log readable without replaying it, which is why the
        log exists at all.

        A field absent from an entry was not changed. So a revision that
        leaves the clock alone writes no clock, and replay cannot set it to
        None, which is what reusing the reinforce kind would have done.
        """
        entries = []
        for before, after in updated:
            entry = {"id": after.id}
            for field in ("salience", "importance", "reinforced", "resting"):
                was = before.metadata.get(field)
                now_ = after.metadata.get(field)
                if now_ != was:
                    entry[field] = now_
                    entry[field + "_before"] = was
            if len(entry) > 1:
                entries.append(entry)
        if entries:
            self._note_item_delta("revise", revised=entries)

    def remove(
        self, ids: "str | list[str]", cache_dir: str | Path | None = None
    ) -> None:
        """Drop these instructions from the corpus and the index.

        Removal compacts rather than tombstoning: the index is rebuilt from
        what is left. Row numbers must line up with ``_instruction_list``, and
        leaving holes in it would mean every scan over that list, the hard-gate
        injection and the mandatory sweep included, had to know about holes.
        Nothing is re-embedded, since the cache holds a vector per text, so the
        cost is restacking an array rather than embedding a corpus. If removal
        ever becomes hot enough for that to matter, masking rows and compacting
        occasionally is the next step, and it is a change behind this method
        rather than in front of it.
        """
        if isinstance(ids, str):
            ids = [ids]
        gone = [i for i in ids if self.corpus.get(i) is not None]
        for inst_id in gone:
            self.corpus.remove(inst_id)
        if not gone or not self._built:
            return
        # Rebuilding states the whole remaining set, so the baseline it writes
        # already records the removal and no separate delta is needed. That
        # makes a removal the one heavy entry in the log, which is acceptable
        # while removal is rare, as it is in the workload this was built for.
        # If removal ever becomes frequent, a compact delta and an incremental
        # discard on the digest are the change, and both already exist
        # (ItemDigest.discard).
        self.build_index(cache_dir or self._cache_dir)

    def _build_row_sets(self) -> None:
        """Compute both maintained sets, if they are not already current.

        In full only when first needed or when the configured mandatory tags
        change, which a caller may do after the index was built.
        """
        tags = tuple(self._config.mandatory_tags or ())
        if self._mandatory_for == tags:
            return
        self._mandatory_for = tags
        self._mandatory = set()
        self._injectable = set()
        self._note_rows(range(len(self._instruction_list)))

    def _note_rows(self, rows) -> None:
        """Bring these rows' membership of both sets up to date."""
        if self._mandatory_for is None:
            return  # nothing cached yet, so nothing stale
        for row in rows:
            inst = self._instruction_list[row]
            if self._is_mandatory(inst):
                self._mandatory.add(row)
            else:
                self._mandatory.discard(row)
            if inst.type != InstructionType.ITEM:
                self._injectable.add(row)
            else:
                self._injectable.discard(row)
