"""Resolve a behavioral genotype to an expressed phenotype."""

from __future__ import annotations

import logging
from typing import Callable


from bear.corpus import Corpus
from bear.models import (
    Dominance,
    Instruction,
    LocusRegistry,
)

logger = logging.getLogger(__name__)


def express(
    corpus: Corpus,
    registry: LocusRegistry,
    locus_key: str = "gene_category",
    *,
    blend_fn: Callable[[str, str], str] | None = None,
    use_cache: bool = True,
) -> list[Instruction]:
    """Resolve diploid genotype to expressed phenotype (lazy evaluation).

    Iterates loci in *registry* and applies dominance rules to determine
    which alleles are expressed from the corpus.  Haploid loci pass
    through unchanged.  Results are cached on the corpus via a
    ``_expressed_cache`` attribute keyed by registry contents, locus key and blender.
    Corpus additions, replacements and removals invalidate the cache.

    Parameters
    ----------
    corpus:
        A child corpus produced by :func:`breed` that may contain diploid
        allele pairs (instructions with ``allele: "a"`` / ``"b"`` in metadata).
    registry:
        The locus registry defining dominance rules.
    locus_key:
        Metadata key identifying an instruction's locus.
    blend_fn:
        Optional callable ``(content_a, content_b) -> blended_content`` for
        co-dominant loci.  When ``None``, co-dominant loci express both
        alleles (equivalent to ``locus_blend``).  A marker-bearing corpus
        should pass a conserving blender (e.g.
        :func:`bear.markers.marker_blend`) so the AI merge of the two
        alleles cannot destroy embedded action markers.  The cache compares
        ``blend_fn`` by identity, so hold it in a variable to benefit from
        caching.  :func:`bear.markers.marker_blend` builds a new function on
        every call, so ``blend_fn=marker_blend()`` written inline never hits
        the cache.
    use_cache:
        Default ``True``: the blended phenotype is computed once and cached on
        the corpus, so the individual expresses stably across accesses.  Pass
        ``False`` to re-resolve on every call — with a non-deterministic
        ``blend_fn`` (e.g. an LLM) this yields a fresh blend per access, i.e.
        stochastic expression of the same genotype.

    Returns
    -------
    list[Instruction]
        The expressed (phenotype) instructions.  Non-locus instructions
        are included as-is.
    """
    # Cache check
    # blend_fn is part of the key because the phenotype depends on it. One
    # corpus expressed with and without a blend must not share a cached answer.
    # Registry contents detect edited dominance rules and avoid object-id reuse.
    cache_key = (registry.model_dump_json(), locus_key, blend_fn)
    cache: (
        dict[tuple[str, str, Callable[[str, str], str] | None], list[Instruction]]
        | None
    ) = getattr(
        corpus,
        "_expressed_cache",
        None,
    )
    if use_cache and cache is not None and cache_key in cache:
        return cache[cache_key]

    # Bucket corpus instructions by locus
    by_locus: dict[str | None, list[Instruction]] = {}
    for inst in corpus:
        locus = inst.metadata.get(locus_key)
        by_locus.setdefault(locus, []).append(inst)

    expressed: list[Instruction] = []

    for loc in registry.loci:
        insts = by_locus.pop(loc.name, [])
        if not insts:
            continue

        if loc.dominance == Dominance.HAPLOID:
            expressed.extend(insts)
            continue

        # Split into allele a and allele b
        allele_a = [i for i in insts if i.metadata.get("allele") == "a"]
        allele_b = [i for i in insts if i.metadata.get("allele") == "b"]
        non_allelic = [i for i in insts if i.metadata.get("allele") not in ("a", "b")]

        # Non-allelic instructions at this locus pass through
        expressed.extend(non_allelic)

        if not allele_a and not allele_b:
            continue

        if loc.dominance in (Dominance.DOMINANT, Dominance.CODOMINANT):
            # Unified score-based expression: emit alleles tied at the max
            # dominance score. Heterozygotes with distinct scores produce a
            # single winner (classical dominance); ties produce codominance.
            # DOMINANT and CODOMINANT enum values are functionally equivalent
            # under per-allele scoring — kept as aliases for backward compat.
            def _score(inst):
                return inst.metadata.get("dominance", 1.0)

            seen: set = set()
            deduped: list[Instruction] = []
            for inst in allele_a + allele_b:
                idx = inst.metadata.get("situation_idx")
                key = (inst.content, idx) if idx is not None else (inst.content,)
                if key not in seen:
                    seen.add(key)
                    deduped.append(inst)

            if not deduped:
                continue

            max_score = max(_score(i) for i in deduped)
            winners = [i for i in deduped if _score(i) == max_score]
            distinct_winner_contents = {i.content for i in winners}

            if blend_fn is not None and len(distinct_winner_contents) > 1:
                # Opt-in AI merge of the co-expressed alleles. With blend_fn
                # None the alleles are expressed verbatim (markers intact by
                # construction); a caller that passes a blend_fn should use a
                # marker-preserving one (bear.markers.marker_blend).
                a_insts = [i for i in winners if i in allele_a]
                b_insts = [i for i in winners if i in allele_b]
                a_text = "\n".join(i.content for i in a_insts)
                b_text = "\n".join(i.content for i in b_insts)
                template = a_insts[0] if a_insts else winners[0]
                blended = template.model_copy(
                    update={
                        "id": template.id.replace("-", "-expressed-", 1),
                        "content": blend_fn(a_text, b_text),
                        "metadata": {
                            **template.metadata,
                            "allele": "expressed",
                            "blend_sources": [
                                [i.id for i in allele_a],
                                [i.id for i in allele_b],
                            ],
                        },
                    }
                )
                expressed.append(blended)
            else:
                expressed.extend(winners)

    # Include non-locus instructions and instructions at unregistered loci
    for locus, insts in by_locus.items():
        expressed.extend(insts)

    # Cache the result (skipped when use_cache is False, so a non-deterministic
    # blend_fn re-blends on every access)
    if use_cache:
        if cache is None:
            cache = {}
            object.__setattr__(corpus, "_expressed_cache", cache)
        cache[cache_key] = expressed

    return expressed
