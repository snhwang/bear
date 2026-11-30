"""Instruction conflicts, supersedes and prerequisite closure."""

from __future__ import annotations
from bear.models import Context, ScoredInstruction
from bear.audit import RetrievalTrace
from bear.scope import passes_gate as _passes_gate


class RelationshipMixin:
    def _resolve_relationships(
        self,
        scored: list[ScoredInstruction],
        trace: RetrievalTrace | None = None,
        context: Context | None = None,
    ) -> tuple[list[ScoredInstruction], set[str]]:
        """Handle conflicts_with, requires, and supersedes relationships.

        Returns the resolved instructions and the ids of those that are there
        only because another requires them, which the top-k cut must not give
        a ranked slot.

        A required instruction is gated like any other. It used not to be:
        ``requires`` read it straight from the corpus and asserted
        ``scope_match=True``, so a shared instruction naming a gated one in
        ``requires`` pulled it into every prompt, whatever the context held.
        With owned and classified items in a corpus that is a leak, and before
        items it already bypassed ownership.

        Selection is not applied here, unlike the gate. ``requires`` is a
        dependency the corpus declares, and selection is what one query asked
        for, so a query's narrowing does not break a stated dependency. The
        gate is not a preference and is applied unconditionally.
        """
        id_map = {s.instruction.id: s for s in scored}
        to_remove: set[str] = set()

        def remove(inst_id: str, reason: str, by: str) -> None:
            to_remove.add(inst_id)
            if trace is not None:
                trace.exclude(inst_id, reason, id_map[inst_id].similarity, by)

        # Resolve in a canonical order (mandatory first, then priority
        # descending, then id), so which instructions survive depends only on
        # which were admitted, never on which happened to be most similar.
        if self._config.restore_ranked_resolution:

            def canonical(items: list[ScoredInstruction]) -> list[ScoredInstruction]:
                return list(items)
        else:

            def canonical(items: list[ScoredInstruction]) -> list[ScoredInstruction]:
                return sorted(
                    items,
                    key=lambda s: (
                        not self._is_mandatory(s.instruction),
                        -s.instruction.priority,
                        s.instruction.id,
                    ),
                )

        for s in canonical(scored):
            inst = s.instruction
            # An instruction already removed is gone, so it removes nothing.
            if inst.id in to_remove and not self._config.restore_removed_acting:
                continue
            inst_mandatory = self._is_mandatory(inst)

            # supersedes: remove lower-priority instructions. Only a mandatory
            # instruction may displace a mandatory one, so a generated memory
            # or evolved instruction cannot switch a safety rule off.
            for sup_id in inst.supersedes:
                if sup_id in id_map and sup_id not in to_remove:
                    if (
                        self._is_mandatory(id_map[sup_id].instruction)
                        and not inst_mandatory
                    ):
                        continue
                    remove(sup_id, "superseded", inst.id)

            # conflicts_with: a mandatory instruction beats a non-mandatory
            # one. Otherwise keep the higher priority.
            for conflict_id in inst.conflicts_with:
                if conflict_id in id_map and conflict_id not in to_remove:
                    other = id_map[conflict_id]
                    other_mandatory = self._is_mandatory(other.instruction)
                    if inst_mandatory != other_mandatory:
                        inst_wins = inst_mandatory
                    else:
                        inst_wins = inst.priority >= other.priority
                    if inst_wins:
                        remove(conflict_id, "conflict", inst.id)
                    else:
                        remove(inst.id, "conflict", conflict_id)
                        # It lost, so it is gone and acts no further.
                        if not self._config.restore_removed_acting:
                            break

        def add_required(of: list[ScoredInstruction]) -> list[ScoredInstruction]:
            """The missing instructions that ``of`` requires, gated, each once."""
            added_now: list[ScoredInstruction] = []
            for s in of:
                if s.instruction.id in to_remove:
                    continue
                for req_id in s.instruction.requires:
                    if req_id not in id_map and req_id not in to_remove:
                        req_inst = self.corpus.get(req_id)
                        if req_inst and not _passes_gate(req_inst, context):
                            if trace is not None:
                                trace.exclude(
                                    req_inst.id, "gate", 0.0, s.instruction.id
                                )
                            continue
                        if req_inst:
                            added = ScoredInstruction(
                                instruction=req_inst,
                                similarity=0.0,
                                scope_match=True,
                                final_score=req_inst.priority / 100.0,
                            )
                            added_now.append(added)
                            # Two instructions requiring the same one add it once.
                            id_map[req_id] = added
                            if trace is not None:
                                trace.admit(req_id, "requires")
            return added_now

        def settle(held: ScoredInstruction, new: ScoredInstruction) -> None:
            """Resolve supersedes and conflicts_with between a chosen and an added one.

            The rules are the first pass's. A mandatory instruction can be
            displaced only by another mandatory one, and in a conflict a
            mandatory one wins, then the higher priority. On a tie the one
            already chosen stays, so a dependency does not evict an equal.
            """
            a, b = held.instruction, new.instruction
            a_mandatory, b_mandatory = self._is_mandatory(a), self._is_mandatory(b)
            if b.id in a.supersedes and not (b_mandatory and not a_mandatory):
                remove(b.id, "superseded", a.id)
            elif a.id in b.supersedes and not (a_mandatory and not b_mandatory):
                remove(a.id, "superseded", b.id)
            elif b.id in a.conflicts_with or a.id in b.conflicts_with:
                if a_mandatory != b_mandatory:
                    a_wins = a_mandatory
                else:
                    a_wins = a.priority >= b.priority
                if a_wins:
                    remove(b.id, "conflict", a.id)
                else:
                    remove(a.id, "conflict", b.id)

        if self._config.restore_unchecked_requires:
            required_to_add = add_required(scored)
        else:
            # Added instructions meet the same relationships as retrieved
            # ones, and their own requirements are added in turn, until
            # nothing new is required. Each instruction is added at most once.
            required_to_add = []
            chosen = canonical([s for s in scored if s.instruction.id not in to_remove])
            frontier = list(chosen)
            while True:
                added_now = canonical(add_required(frontier))
                if not added_now:
                    break
                for new in added_now:
                    for held in chosen:
                        if held.instruction.id in to_remove:
                            continue
                        settle(held, new)
                        if new.instruction.id in to_remove:
                            break
                    if new.instruction.id not in to_remove:
                        chosen.append(new)
                required_to_add.extend(added_now)
                chosen = canonical(chosen)
                frontier = [s for s in added_now if s.instruction.id not in to_remove]

            # Closure: an instruction never appears without what it requires.
            # One whose prerequisite is unavailable (gated out, displaced, or
            # not in the corpus) is dropped, and the drop cascades to what
            # required it. A mandatory one stays and its missing prerequisites
            # are recorded. Members of a cycle stay together while all of
            # them are available.
            kept = [
                s
                for s in [*scored, *required_to_add]
                if s.instruction.id not in to_remove
            ]
            kept_ids = {s.instruction.id for s in kept}
            changed = True
            while changed:
                changed = False
                for s in kept:
                    sid = s.instruction.id
                    if sid not in kept_ids or self._is_mandatory(s.instruction):
                        continue
                    missing = [r for r in s.instruction.requires if r not in kept_ids]
                    if missing:
                        remove(sid, "prerequisite", missing[0])
                        kept_ids.discard(sid)
                        changed = True
            # An instruction that is here only because another required it
            # stays only while a chain of requires from an instruction that
            # is here on its own merit still reaches it. So dropping a
            # dependent does not strand what was added for it, and added
            # instructions that require each other do not keep each other.
            added_ids = {s.instruction.id for s in required_to_add}
            by_id = {s.instruction.id: s for s in kept}
            reached = {sid for sid in kept_ids if sid not in added_ids}
            pending = [r for sid in reached for r in by_id[sid].instruction.requires]
            while pending:
                rid = pending.pop()
                if rid in reached or rid not in kept_ids:
                    continue
                reached.add(rid)
                pending.extend(by_id[rid].instruction.requires)
            for sid in sorted(added_ids & kept_ids - reached):
                remove(sid, "unrequired", None)
                kept_ids.discard(sid)
            if trace is not None:
                for s in kept:
                    sid = s.instruction.id
                    if sid in kept_ids and self._is_mandatory(s.instruction):
                        missing = [
                            r for r in s.instruction.requires if r not in kept_ids
                        ]
                        if missing:
                            trace.missing_prerequisites[sid] = missing

        result = [s for s in scored if s.instruction.id not in to_remove]
        result.extend(s for s in required_to_add if s.instruction.id not in to_remove)
        if self._config.restore_unchecked_requires:
            return result, set()
        return result, {
            s.instruction.id
            for s in required_to_add
            if s.instruction.id not in to_remove
        }

    def _top_k_keeping_mandatory(
        self,
        scored: list[ScoredInstruction],
        top_k: int,
        required_only: set[str] | frozenset[str] = frozenset(),
    ) -> list[ScoredInstruction]:
        """Cut sorted ``scored`` to ``top_k`` without dropping a mandatory one.

        Mandatory instructions keep their place in the ranking and the rest
        fill the remaining slots. An instruction in ``required_only`` is there
        only because another requires it, so it never takes a slot. The
        prerequisites of every kept instruction are then kept too, in their
        place, as mandatory ones are, so the cut never leaves an instruction
        without what it requires, nor keeps one that was there only for a
        dependent it cut. The result is longer than ``top_k`` only when there
        are more mandatory instructions than ``top_k`` or when prerequisites
        were added.
        """
        n_mandatory = sum(1 for s in scored if self._is_mandatory(s.instruction))
        room = max(0, top_k - n_mandatory)
        result: list[ScoredInstruction] = []
        for s in scored:
            if self._is_mandatory(s.instruction):
                result.append(s)
            elif s.instruction.id in required_only:
                continue
            elif room > 0:
                result.append(s)
                room -= 1
        if self._config.restore_unchecked_requires:
            return result
        by_id = {s.instruction.id: s for s in scored}
        kept = {s.instruction.id for s in result}
        pending = [r for s in result for r in s.instruction.requires]
        while pending:
            rid = pending.pop()
            if rid in kept or rid not in by_id:
                continue
            kept.add(rid)
            pending.extend(by_id[rid].instruction.requires)
        if len(kept) == len(result):
            return result
        return [s for s in scored if s.instruction.id in kept]
