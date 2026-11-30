"""Behavioral inheritance, recombination and mutation."""

from __future__ import annotations

import logging
import random
from dataclasses import dataclass, field
from typing import Any, Callable

from pydantic import BaseModel, Field

from bear.corpus import Corpus
from bear.models import (
    GeneLocus,
    Dominance,
    Instruction,
    InstructionType,
    LocusRegistry,
    CrossoverMethod,
    ScopeCondition,
)

logger = logging.getLogger(__name__)


class BreedingConfig(BaseModel):
    """Configuration for corpus breeding (recombination of two parent corpora)."""

    crossover_rate: float = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description=(
            "Probability that each non-persona instruction is inherited. "
            "Only used for instructions without a locus when locus_key is set, "
            "or for all instructions when locus_key is None (legacy mode)."
        ),
    )
    locus_key: str | None = Field(
        default=None,
        description=(
            "Metadata key that identifies an instruction's locus (gene slot). "
            "When set, breeding groups instructions by locus and picks one "
            "parent's version per locus (like biological meiosis). "
            "When None, uses legacy per-instruction crossover_rate sampling."
        ),
    )
    locus_blend: bool = Field(
        default=False,
        description=(
            "When True and locus_key is set, inherit instructions from BOTH "
            "parents at each shared locus (co-dominant expression). "
            "When False, pick one parent per locus (50/50 coin flip)."
        ),
    )
    persona_priority: int = Field(
        default=80,
        ge=0,
        le=100,
        description="Priority assigned to the child's blended persona instruction",
    )
    persona_template: str = Field(
        default=(
            "You are {child_name}, a unique individual who inherited traits "
            "from two mentors. From {parent_a_name} you learned: "
            "{parent_a_persona}. From {parent_b_name} you learned: "
            "{parent_b_persona}. You blend these influences into your own "
            "distinct personality."
        ),
        description=(
            "Template for the child persona. Available placeholders: "
            "{child_name}, {parent_a_name}, {parent_b_name}, "
            "{parent_a_persona}, {parent_b_persona}"
        ),
    )
    exclude_types: list[InstructionType] = Field(
        default_factory=lambda: [InstructionType.PERSONA],
        description=(
            "Instruction types excluded from recombination inheritance. "
            "PERSONA is always excluded (handled separately)."
        ),
    )
    exclude_tags: list[str] = Field(
        default_factory=list,
        description="Instructions with any of these tags are never inherited",
    )
    child_tags: list[str] = Field(
        default_factory=list,
        description=(
            "Extra tags applied to every child instruction. "
            "The child_name is always added as a tag automatically."
        ),
    )
    scope_to_child: bool = Field(
        default=True,
        description=(
            "If True, every inherited instruction is re-scoped with "
            "required_tags=[child_name], plus any of the parent's required "
            "tags listed in preserve_required_tags. If False, the parent's "
            "scope is preserved."
        ),
    )
    preserve_required_tags: list[str] = Field(
        default_factory=lambda: ["knowledge-diffusion"],
        description=(
            "Required tags that describe when a gene is expressed rather than "
            "who owns it, kept when scope_to_child re-scopes an inherited "
            "instruction. The default keeps a memory lens confined to "
            "absorption: without it, a lens scoped [parent, knowledge-diffusion] "
            "would become [child] and act while the child speaks. Tags not "
            "present on an instruction have no effect, so the default leaves "
            "other corpora unchanged."
        ),
    )
    always_inherit_tags: list[str] = Field(
        default_factory=lambda: ["access"],
        description=(
            "Instructions carrying any of these tags bypass crossover, locus "
            "selection and mutation: the child inherits every one of them "
            "from both parents. A policy both parents carry is inherited "
            "once, from parent A. Both copies must have the same content, "
            "type, priority, tags and scope. The parent and child names and "
            "child_tags are ignored in the tags. They are ignored in the "
            "scope only when scope_to_child re-scopes the child's copy. "
            "Without it each copy keeps its parent's scope, so the scopes "
            "must match exactly. The default covers access policies, so a "
            "child can never lose a parent's restriction by chance. A reader "
            "of the policies should combine them restrictively (BEAR Parlor's "
            "gate allows only what every policy allows and denies what any "
            "denies). exclude_tags still takes precedence."
        ),
    )
    seed: int | None = Field(
        default=None,
        description=(
            "RNG seed for deterministic breeding. If None, breed() falls "
            "back to hash(child_name), which varies with PYTHONHASHSEED, so "
            "the result can differ between processes. Pass a seed for "
            "reproducible breeding."
        ),
    )
    locus_registry: LocusRegistry | None = Field(
        default=None,
        description=(
            "Optional registry of declared loci. When set, locus names "
            "in instruction metadata are validated against this registry."
        ),
    )
    crossover_method: CrossoverMethod = Field(
        default=CrossoverMethod.TAGGED,
        description=(
            "Crossover strategy. TAGGED is existing per-locus coin flip. "
            "SINGLE_POINT, TWO_POINT, and UNIFORM require a locus_registry "
            "where every locus has a defined position."
        ),
    )
    strict_unregistered: bool = Field(
        default=False,
        description=(
            "When True and a positional crossover method is used, raise "
            "ValueError if any instruction references a locus not in the "
            "registry. When False (default), warn and fall back to "
            "crossover_rate sampling."
        ),
    )
    mutation_rate: float = Field(
        default=0.0,
        ge=0.0,
        le=1.0,
        description=(
            "Probability that each inherited instruction is passed through "
            "the mutator function. Requires mutator to be set."
        ),
    )
    mutator: Callable[[Instruction, random.Random], Instruction | None] | None = Field(
        default=None,
        description=(
            "Optional mutation function applied per-instruction after "
            "crossover. Receives the child instruction and the breed RNG. "
            "Return a modified instruction, or None to drop it (lethal "
            "mutation). Only called when random() < mutation_rate."
        ),
        exclude=True,  # not serialisable
    )


@dataclass
class BreedResult:
    """Output of the breed() function."""

    child: Corpus
    child_name: str
    parent_a_name: str
    parent_b_name: str
    persona: Instruction
    inherited_count: int
    from_a_count: int
    from_b_count: int
    skipped_ids: list[str]
    seed_used: int
    locus_choices: dict[str, str] = field(default_factory=dict)
    """Maps locus name -> parent name chosen (or 'both' if locus_blend)."""
    crossover_points: list[int] = field(default_factory=list)
    """Cut point(s) used for positional recombination (empty for TAGGED)."""
    parent_mask: list[bool] | None = field(default=None)
    """Per-locus parent selection mask for positional crossover.
    True = parent A, False = parent B.  None for TAGGED mode."""
    genotype: dict[str, tuple[str, str]] = field(default_factory=dict)
    """Maps locus name -> (allele_a_id, allele_b_id) for diploid loci.
    Empty when all loci are haploid."""
    mutated_ids: list[str] = field(default_factory=list)
    """IDs of instructions that were mutated by the mutator function."""


def _find_persona_content(corpus: Corpus, default: str) -> str:
    """Return content of the first PERSONA instruction, or *default*."""
    for inst in corpus:
        if inst.type == InstructionType.PERSONA:
            return inst.content
    return default


def _make_child_instruction(
    inst: Instruction,
    parent_name: str,
    child_name: str,
    base_tags: list[str],
    config: BreedingConfig,
    seed: int,
) -> Instruction:
    """Build a child instruction from a parent instruction."""
    new_id = f"{child_name}-{inst.id}"
    update: dict[str, Any] = {
        "id": new_id,
        # Order-preserving dedupe. A set would order the tags by string
        # hash, which changes with PYTHONHASHSEED. The tags feed the
        # embedded text and the index version, so they must not.
        "tags": list(dict.fromkeys(inst.tags + base_tags)),
        "metadata": {
            **inst.metadata,
            "inherited_from": parent_name,
            "original_id": inst.id,
            "breed_seed": seed,
        },
    }
    if config.scope_to_child:
        # Ownership passes to the child. Expression context (e.g. the
        # knowledge-diffusion facet that confines a lens to absorption) is
        # part of the gene and is inherited with it.
        kept = [
            t
            for t in inst.scope.required_tags
            if t in config.preserve_required_tags and t != child_name
        ]
        update["scope"] = ScopeCondition(required_tags=[child_name, *kept])
    return inst.model_copy(update=update)


def _policy_key(inst: Instruction, name_tags: set[str], rescoped: bool) -> tuple:
    """Identify an always-inherited policy apart from lineage names.

    Two copies with the same key are the same policy. The key holds the
    content, type, priority, tags and scope. The names are always removed
    from the tags. They are removed from the scope's tags and required_tags
    only when *rescoped* is True (scope_to_child), because the child's copy
    then gets a new scope built from the child's name. Otherwise each copy
    keeps its parent's scope, so the scopes must match exactly, names
    included. A copy scoped to another parent applies in another context
    and is kept. Tag order is ignored in the tags and in the scope's tags
    and required_tags. Actions, requires, conflicts_with, supersedes and
    metadata are not compared.
    """
    drop = name_tags if rescoped else set()
    scope = inst.scope.model_copy(
        update={
            "tags": sorted(set(inst.scope.tags) - drop),
            "required_tags": sorted(set(inst.scope.required_tags) - drop),
        }
    )
    return (
        inst.content,
        inst.type,
        inst.priority,
        frozenset(set(inst.tags) - name_tags),
        scope.model_dump_json(),
    )


def _eligible_instructions(
    corpus: Corpus,
    parent_name: str,
    exclude_types: set[InstructionType],
    exclude_tag_set: set[str],
) -> tuple[list[tuple[Instruction, str]], list[str]]:
    """Filter a parent corpus, returning (eligible, skipped_ids)."""
    eligible: list[tuple[Instruction, str]] = []
    skipped: list[str] = []
    for inst in corpus:
        if inst.type in exclude_types:
            skipped.append(inst.id)
            continue
        if exclude_tag_set and (set(inst.tags) & exclude_tag_set):
            skipped.append(inst.id)
            continue
        eligible.append((inst, parent_name))
    return eligible, skipped


def _breed_by_crossover(
    eligible_a: list[tuple[Instruction, str]],
    eligible_b: list[tuple[Instruction, str]],
    parent_a_name: str,
    child_name: str,
    base_tags: list[str],
    config: BreedingConfig,
    seed: int,
    rng: random.Random,
) -> tuple[list[Instruction], int, int]:
    """Legacy breeding: per-instruction crossover_rate sampling."""
    result: list[Instruction] = []
    from_a = from_b = 0
    for inst, p_name in eligible_a + eligible_b:
        if rng.random() >= config.crossover_rate:
            continue
        child_inst = _make_child_instruction(
            inst,
            p_name,
            child_name,
            base_tags,
            config,
            seed,
        )
        result.append(child_inst)
        if p_name == parent_a_name:
            from_a += 1
        else:
            from_b += 1
    return result, from_a, from_b


def _locus_dominance(
    locus_name: str,
    registry: LocusRegistry | None,
) -> Dominance:
    """Look up the dominance model for a locus, defaulting to HAPLOID."""
    if registry is None:
        return Dominance.HAPLOID
    loc = registry.by_name(locus_name)
    if loc is None:
        return Dominance.HAPLOID
    return loc.dominance


def _meiotic_gamete(
    insts: list[tuple[Instruction, str]],
    rng: random.Random,
) -> list[tuple[Instruction, str]]:
    """Sample one allele from a (possibly diploid) parent's instructions at a locus.

    If *insts* contains both ``allele:"a"`` and ``allele:"b"`` markers — i.e.
    the parent is itself diploid at this locus — randomly pick one allele
    (Mendelian segregation) and return only that allele's instructions.
    Otherwise (haploid parent, hemizygous, or no allele markers), return
    *insts* unchanged.
    """
    has_a = any(i.metadata.get("allele") == "a" for i, _ in insts)
    has_b = any(i.metadata.get("allele") == "b" for i, _ in insts)
    if not (has_a and has_b):
        return insts
    chosen = "a" if rng.random() < 0.5 else "b"
    return [(i, p) for i, p in insts if i.metadata.get("allele") == chosen]


def _make_diploid_pair(
    a_insts: list[tuple[Instruction, str]],
    b_insts: list[tuple[Instruction, str]],
    parent_a_name: str,
    child_name: str,
    base_tags: list[str],
    config: BreedingConfig,
    seed: int,
    rng: random.Random,
) -> tuple[list[Instruction], int, int, dict[str, tuple[str, str]]]:
    """Create a diploid allele pair from both parents' instructions.

    Performs meiosis on each parent's contribution: if a parent is itself
    diploid at this locus (carries both ``allele:"a"`` and ``allele:"b"``
    instructions), one allele is randomly selected to form that parent's
    gamete. The selected allele is then re-labeled in the child as ``"a"``
    (from parent A's gamete) or ``"b"`` (from parent B's gamete). This
    enforces Mendelian segregation across generations.

    Returns (instructions, from_a, from_b, genotype_entries).
    Each instruction gets ``allele: "a"`` or ``allele: "b"`` in metadata.
    """
    a_insts = _meiotic_gamete(a_insts, rng)
    b_insts = _meiotic_gamete(b_insts, rng)

    result: list[Instruction] = []
    from_a = from_b = 0
    genotype: dict[str, tuple[str, str]] = {}

    # Build allele-a instructions (from parent A)
    a_ids: list[str] = []
    for inst, p_name in a_insts:
        child_inst = _make_child_instruction(
            inst,
            p_name,
            child_name,
            base_tags,
            config,
            seed,
        )
        # Suffix the ID with allele marker to avoid collisions
        allele_id = child_inst.id + "-allele-a"
        child_inst = child_inst.model_copy(
            update={
                "id": allele_id,
                "metadata": {**child_inst.metadata, "allele": "a"},
            }
        )
        result.append(child_inst)
        a_ids.append(child_inst.id)
        if p_name == parent_a_name:
            from_a += 1
        else:
            from_b += 1

    # Build allele-b instructions (from parent B)
    b_ids: list[str] = []
    for inst, p_name in b_insts:
        child_inst = _make_child_instruction(
            inst,
            p_name,
            child_name,
            base_tags,
            config,
            seed,
        )
        allele_id = child_inst.id + "-allele-b"
        child_inst = child_inst.model_copy(
            update={
                "id": allele_id,
                "metadata": {**child_inst.metadata, "allele": "b"},
            }
        )
        result.append(child_inst)
        b_ids.append(child_inst.id)
        if p_name == parent_a_name:
            from_a += 1
        else:
            from_b += 1

    # Record genotype: use first allele ID from each side (common case: 1 per locus)
    a_key = a_ids[0] if a_ids else ""
    b_key = b_ids[0] if b_ids else ""
    if a_key or b_key:
        # Use the locus name from the first instruction's metadata
        first_inst = a_insts[0][0] if a_insts else b_insts[0][0]
        locus_name = first_inst.metadata.get(config.locus_key or "", "")
        if locus_name:
            genotype[locus_name] = (a_key, b_key)

    return result, from_a, from_b, genotype


def _breed_by_locus(
    eligible_a: list[tuple[Instruction, str]],
    eligible_b: list[tuple[Instruction, str]],
    parent_a_name: str,
    parent_b_name: str,
    child_name: str,
    base_tags: list[str],
    config: BreedingConfig,
    seed: int,
    rng: random.Random,
) -> tuple[list[Instruction], int, int, dict[str, str], dict[str, tuple[str, str]]]:
    """Locus-based breeding: group by metadata[locus_key], pick per locus.

    Returns ``(instructions, from_a, from_b, locus_choices, genotype)``.
    """
    locus_key = config.locus_key
    assert locus_key is not None

    # Bucket instructions by locus for each parent
    def _bucket(
        eligible: list[tuple[Instruction, str]],
    ) -> dict[str | None, list[tuple[Instruction, str]]]:
        by_locus: dict[str | None, list[tuple[Instruction, str]]] = {}
        for inst, p_name in eligible:
            locus = inst.metadata.get(locus_key)
            by_locus.setdefault(locus, []).append((inst, p_name))
        return by_locus

    a_loci = _bucket(eligible_a)
    b_loci = _bucket(eligible_b)

    all_loci = (set(a_loci.keys()) | set(b_loci.keys())) - {None}

    result: list[Instruction] = []
    from_a = from_b = 0
    locus_choices: dict[str, str] = {}
    genotype: dict[str, tuple[str, str]] = {}

    # Locus-based recombination: pick one parent per locus
    for locus in sorted(all_loci):
        a_insts = a_loci.get(locus, [])
        b_insts = b_loci.get(locus, [])

        dom = _locus_dominance(locus, config.locus_registry)

        if a_insts and b_insts:
            if dom != Dominance.HAPLOID:
                # Diploid: inherit both alleles
                pair_insts, pa, pb, geno = _make_diploid_pair(
                    a_insts,
                    b_insts,
                    parent_a_name,
                    child_name,
                    base_tags,
                    config,
                    seed,
                    rng,
                )
                result.extend(pair_insts)
                from_a += pa
                from_b += pb
                genotype.update(geno)
                locus_choices[locus] = "diploid"
            elif config.locus_blend:
                chosen = a_insts + b_insts
                locus_choices[locus] = "both"
                for inst, p_name in chosen:
                    child_inst = _make_child_instruction(
                        inst,
                        p_name,
                        child_name,
                        base_tags,
                        config,
                        seed,
                    )
                    result.append(child_inst)
                    if p_name == parent_a_name:
                        from_a += 1
                    else:
                        from_b += 1
            else:
                if rng.random() < 0.5:
                    chosen = a_insts
                    locus_choices[locus] = parent_a_name
                else:
                    chosen = b_insts
                    locus_choices[locus] = parent_b_name
                for inst, p_name in chosen:
                    child_inst = _make_child_instruction(
                        inst,
                        p_name,
                        child_name,
                        base_tags,
                        config,
                        seed,
                    )
                    result.append(child_inst)
                    if p_name == parent_a_name:
                        from_a += 1
                    else:
                        from_b += 1
        elif a_insts:
            chosen = a_insts
            locus_choices[locus] = parent_a_name
            if dom != Dominance.HAPLOID:
                # Hemizygous diploid: same allele in both slots
                pair_insts, pa, pb, geno = _make_diploid_pair(
                    a_insts,
                    a_insts,
                    parent_a_name,
                    child_name,
                    base_tags,
                    config,
                    seed,
                    rng,
                )
                result.extend(pair_insts)
                from_a += pa
                from_b += pb
                genotype.update(geno)
                locus_choices[locus] = "diploid"
            else:
                for inst, p_name in chosen:
                    child_inst = _make_child_instruction(
                        inst,
                        p_name,
                        child_name,
                        base_tags,
                        config,
                        seed,
                    )
                    result.append(child_inst)
                    if p_name == parent_a_name:
                        from_a += 1
                    else:
                        from_b += 1
        else:
            chosen = b_insts
            locus_choices[locus] = parent_b_name
            if dom != Dominance.HAPLOID:
                pair_insts, pa, pb, geno = _make_diploid_pair(
                    b_insts,
                    b_insts,
                    parent_a_name,
                    child_name,
                    base_tags,
                    config,
                    seed,
                    rng,
                )
                result.extend(pair_insts)
                from_a += pa
                from_b += pb
                genotype.update(geno)
                locus_choices[locus] = "diploid"
            else:
                for inst, p_name in chosen:
                    child_inst = _make_child_instruction(
                        inst,
                        p_name,
                        child_name,
                        base_tags,
                        config,
                        seed,
                    )
                    result.append(child_inst)
                    if p_name == parent_a_name:
                        from_a += 1
                    else:
                        from_b += 1

    # Locus-less instructions: fall back to crossover_rate
    for inst, p_name in a_loci.get(None, []) + b_loci.get(None, []):
        if rng.random() >= config.crossover_rate:
            continue
        child_inst = _make_child_instruction(
            inst,
            p_name,
            child_name,
            base_tags,
            config,
            seed,
        )
        result.append(child_inst)
        if p_name == parent_a_name:
            from_a += 1
        else:
            from_b += 1

    return result, from_a, from_b, locus_choices, genotype


def _linkage_boundaries(
    ordered_loci: list["GeneLocus"],
) -> list[int]:
    """Return indices where the linkage group changes in the ordered locus list.

    These are the "natural" crossover points — positions between linkage
    groups where recombination is most likely in a linked genome.
    Returns indices in the range ``[1, len(ordered_loci) - 1]``.
    """

    boundaries: list[int] = []
    for i in range(1, len(ordered_loci)):
        prev_group = ordered_loci[i - 1].linkage_group
        curr_group = ordered_loci[i].linkage_group
        # A boundary exists when the group changes (and both are defined)
        if (
            prev_group is not None
            and curr_group is not None
            and prev_group != curr_group
        ):
            boundaries.append(i)
        elif prev_group is None or curr_group is None:
            # Ungrouped loci are always potential boundaries
            boundaries.append(i)
    return boundaries


def _build_parent_mask(
    method: CrossoverMethod,
    n_loci: int,
    rng: random.Random,
    ordered_loci: list["GeneLocus"] | None = None,
) -> tuple[list[bool], list[int]]:
    """Generate a parent-selection mask over *n_loci* ordered positions.

    Returns ``(mask, crossover_points)`` where ``mask[i] is True`` means
    "take locus *i* from parent A" and ``False`` means parent B.

    When *ordered_loci* is provided and loci have ``linkage_group`` set,
    single-point and two-point crossover prefer cut points at linkage
    group boundaries.
    """
    if n_loci == 0:
        return [], []

    # Determine candidate crossover positions respecting linkage
    boundaries: list[int] | None = None
    if ordered_loci is not None:
        boundaries = _linkage_boundaries(ordered_loci)
        if not boundaries:
            boundaries = None  # fall back to any position

    if method == CrossoverMethod.SINGLE_POINT:
        if boundaries and len(boundaries) >= 1:
            k = rng.choice(boundaries)
        else:
            k = rng.randint(1, max(1, n_loci - 1))
        mask = [i < k for i in range(n_loci)]
        return mask, [k]

    if method == CrossoverMethod.TWO_POINT:
        if boundaries and len(boundaries) >= 2:
            pts = sorted(rng.sample(boundaries, 2))
        elif boundaries and len(boundaries) == 1:
            # One boundary + one random
            other_candidates = [i for i in range(1, n_loci) if i not in boundaries]
            if other_candidates:
                pts = sorted([boundaries[0], rng.choice(other_candidates)])
            else:
                pts = [boundaries[0], boundaries[0]]
        else:
            pts = sorted(
                rng.sample(range(1, max(2, n_loci)), min(2, max(1, n_loci - 1)))
            )
            if len(pts) == 1:
                pts = [pts[0], pts[0]]
        k1, k2 = pts
        mask = [not (k1 <= i < k2) for i in range(n_loci)]
        return mask, [k1, k2]

    # UNIFORM — linkage groups don't affect uniform crossover
    mask = [rng.random() < 0.5 for _ in range(n_loci)]
    return mask, []


def _breed_positional(
    eligible_a: list[tuple[Instruction, str]],
    eligible_b: list[tuple[Instruction, str]],
    parent_a_name: str,
    parent_b_name: str,
    child_name: str,
    base_tags: list[str],
    config: BreedingConfig,
    seed: int,
    rng: random.Random,
) -> tuple[
    list[Instruction],
    int,
    int,
    dict[str, str],
    list[int],
    list[bool],
    dict[str, tuple[str, str]],
]:
    """Positional recombination: uses locus ordering for classical crossover.

    Returns ``(instructions, from_a, from_b, locus_choices, crossover_points,
    parent_mask, genotype)``.
    """
    locus_key = config.locus_key
    assert locus_key is not None
    registry = config.locus_registry
    assert registry is not None

    ordered_loci = registry.ordered()
    locus_names = [loc.name for loc in ordered_loci]

    # Bucket instructions by locus for each parent
    def _bucket(
        eligible: list[tuple[Instruction, str]],
    ) -> dict[str | None, list[tuple[Instruction, str]]]:
        by_locus: dict[str | None, list[tuple[Instruction, str]]] = {}
        for inst, p_name in eligible:
            locus = inst.metadata.get(locus_key)
            by_locus.setdefault(locus, []).append((inst, p_name))
        return by_locus

    a_loci = _bucket(eligible_a)
    b_loci = _bucket(eligible_b)

    # Generate the parent-selection mask over the ordered positions
    mask, crossover_points = _build_parent_mask(
        config.crossover_method,
        len(locus_names),
        rng,
        ordered_loci=ordered_loci,
    )

    result: list[Instruction] = []
    from_a = from_b = 0
    locus_choices: dict[str, str] = {}
    genotype: dict[str, tuple[str, str]] = {}

    for idx, locus_name in enumerate(locus_names):
        a_insts = a_loci.get(locus_name, [])
        b_insts = b_loci.get(locus_name, [])
        dom = ordered_loci[idx].dominance

        if a_insts and b_insts:
            if dom != Dominance.HAPLOID:
                # Diploid: inherit both alleles regardless of mask
                pair_insts, pa, pb, geno = _make_diploid_pair(
                    a_insts,
                    b_insts,
                    parent_a_name,
                    child_name,
                    base_tags,
                    config,
                    seed,
                    rng,
                )
                result.extend(pair_insts)
                from_a += pa
                from_b += pb
                genotype.update(geno)
                locus_choices[locus_name] = "diploid"
            elif config.locus_blend:
                chosen = a_insts + b_insts
                locus_choices[locus_name] = "both"
                for inst, p_name in chosen:
                    child_inst = _make_child_instruction(
                        inst,
                        p_name,
                        child_name,
                        base_tags,
                        config,
                        seed,
                    )
                    result.append(child_inst)
                    if p_name == parent_a_name:
                        from_a += 1
                    else:
                        from_b += 1
            else:
                take_a = mask[idx]
                if take_a:
                    chosen = a_insts
                    locus_choices[locus_name] = parent_a_name
                else:
                    chosen = b_insts
                    locus_choices[locus_name] = parent_b_name
                for inst, p_name in chosen:
                    child_inst = _make_child_instruction(
                        inst,
                        p_name,
                        child_name,
                        base_tags,
                        config,
                        seed,
                    )
                    result.append(child_inst)
                    if p_name == parent_a_name:
                        from_a += 1
                    else:
                        from_b += 1
        elif a_insts:
            locus_choices[locus_name] = parent_a_name
            if dom != Dominance.HAPLOID:
                pair_insts, pa, pb, geno = _make_diploid_pair(
                    a_insts,
                    a_insts,
                    parent_a_name,
                    child_name,
                    base_tags,
                    config,
                    seed,
                    rng,
                )
                result.extend(pair_insts)
                from_a += pa
                from_b += pb
                genotype.update(geno)
                locus_choices[locus_name] = "diploid"
            else:
                for inst, p_name in a_insts:
                    child_inst = _make_child_instruction(
                        inst,
                        p_name,
                        child_name,
                        base_tags,
                        config,
                        seed,
                    )
                    result.append(child_inst)
                    if p_name == parent_a_name:
                        from_a += 1
                    else:
                        from_b += 1
        elif b_insts:
            locus_choices[locus_name] = parent_b_name
            if dom != Dominance.HAPLOID:
                pair_insts, pa, pb, geno = _make_diploid_pair(
                    b_insts,
                    b_insts,
                    parent_a_name,
                    child_name,
                    base_tags,
                    config,
                    seed,
                    rng,
                )
                result.extend(pair_insts)
                from_a += pa
                from_b += pb
                genotype.update(geno)
                locus_choices[locus_name] = "diploid"
            else:
                for inst, p_name in b_insts:
                    child_inst = _make_child_instruction(
                        inst,
                        p_name,
                        child_name,
                        base_tags,
                        config,
                        seed,
                    )
                    result.append(child_inst)
                    if p_name == parent_a_name:
                        from_a += 1
                    else:
                        from_b += 1
        else:
            continue

    # Handle loci present in parents but not in the registry (unregistered)
    registered_names = set(locus_names)
    unregistered_loci: set[str] = set()
    for locus in list(a_loci.keys()) + list(b_loci.keys()):
        if locus is not None and locus not in registered_names:
            unregistered_loci.add(locus)

    if unregistered_loci and config.strict_unregistered:
        raise ValueError(
            f"strict_unregistered is True but instructions reference "
            f"loci not in the registry: {sorted(unregistered_loci)}"
        )

    for locus in sorted(unregistered_loci):
        logger.warning(
            "Locus %r not in registry — falling back to crossover_rate",
            locus,
        )
        for src in (a_loci, b_loci):
            for inst, p_name in src.get(locus, []):
                if rng.random() < config.crossover_rate:
                    child_inst = _make_child_instruction(
                        inst,
                        p_name,
                        child_name,
                        base_tags,
                        config,
                        seed,
                    )
                    if child_inst.id not in {r.id for r in result}:
                        result.append(child_inst)
                        if p_name == parent_a_name:
                            from_a += 1
                        else:
                            from_b += 1

    # Locus-less instructions: fall back to crossover_rate
    for inst, p_name in a_loci.get(None, []) + b_loci.get(None, []):
        if rng.random() >= config.crossover_rate:
            continue
        child_inst = _make_child_instruction(
            inst,
            p_name,
            child_name,
            base_tags,
            config,
            seed,
        )
        result.append(child_inst)
        if p_name == parent_a_name:
            from_a += 1
        else:
            from_b += 1

    return result, from_a, from_b, locus_choices, crossover_points, mask, genotype


def breed(
    parent_a: Corpus,
    parent_b: Corpus,
    child_name: str,
    parent_a_name: str = "parent_a",
    parent_b_name: str = "parent_b",
    config: BreedingConfig | None = None,
    *,
    custom_persona: str | None = None,
) -> BreedResult:
    """Create a child corpus by crossing over instructions from two parents.

    When ``config.locus_key`` is set, instructions are grouped by the
    value of ``instruction.metadata[locus_key]`` and one parent's version
    is chosen per locus (like biological meiosis).  Every locus present
    in either parent is represented in the offspring.

    When ``config.locus_key`` is None (default), the legacy behavior
    applies: each instruction is independently inherited with probability
    ``config.crossover_rate``.

    Lineage is recorded in each inherited instruction's ``metadata``
    dict with keys ``inherited_from``, ``original_id``, and
    ``breed_seed``.
    """
    config = config or BreedingConfig()

    # Resolve seed and RNG
    seed = config.seed if config.seed is not None else hash(child_name)
    rng = random.Random(seed)

    # Base tags for all child instructions
    base_tags = [child_name] + list(config.child_tags)

    # Build persona
    if custom_persona is not None:
        persona_content = custom_persona
    else:
        a_persona = _find_persona_content(parent_a, default=parent_a_name)
        b_persona = _find_persona_content(parent_b, default=parent_b_name)
        persona_content = config.persona_template.format_map(
            {
                "child_name": child_name.title(),
                "parent_a_name": parent_a_name.title(),
                "parent_b_name": parent_b_name.title(),
                "parent_a_persona": a_persona,
                "parent_b_persona": b_persona,
            }
        )

    persona_scope = (
        ScopeCondition(required_tags=[child_name])
        if config.scope_to_child
        else ScopeCondition()
    )
    persona_inst = Instruction(
        id=f"{child_name}-persona",
        type=InstructionType.PERSONA,
        priority=config.persona_priority,
        content=persona_content,
        scope=persona_scope,
        tags=base_tags + ["personality"],
        metadata={
            "bred_from": [parent_a_name, parent_b_name],
            "breed_seed": seed,
        },
    )

    child = Corpus()
    child.add(persona_inst)

    # Exclusion sets — PERSONA is always excluded from recombination
    exclude_types = set(config.exclude_types)
    exclude_types.add(InstructionType.PERSONA)
    exclude_tag_set = set(config.exclude_tags)

    # Filter eligible instructions from each parent
    eligible_a, skipped_a = _eligible_instructions(
        parent_a,
        parent_a_name,
        exclude_types,
        exclude_tag_set,
    )
    eligible_b, skipped_b = _eligible_instructions(
        parent_b,
        parent_b_name,
        exclude_types,
        exclude_tag_set,
    )
    skipped_ids = skipped_a + skipped_b

    # Always-inherited instructions (access policies by default) leave the
    # crossover pool and go to the child from both parents
    always_tag_set = set(config.always_inherit_tags)
    always: list[Instruction] = []
    if always_tag_set:
        # Name tags record lineage, not policy. A copy from parent B that
        # matches one from parent A apart from these names is the same
        # policy, so the child keeps parent A's copy only. Otherwise
        # self-crossing would double the policies every generation. Names
        # in the scope are ignored only with scope_to_child (see _policy_key).
        name_tags = {parent_a_name, parent_b_name, child_name, *config.child_tags}
        from_parent_a: set[tuple] = set()
        for pool, first in ((eligible_a, True), (eligible_b, False)):
            keep = []
            for inst, pname in pool:
                if set(inst.tags) & always_tag_set:
                    key = _policy_key(inst, name_tags, config.scope_to_child)
                    if first:
                        from_parent_a.add(key)
                    elif key in from_parent_a:
                        continue
                    ci = _make_child_instruction(
                        inst, pname, child_name, base_tags, config, seed
                    )
                    if any(a.id == ci.id for a in always):
                        # same id in both parents: Corpus.add would replace
                        # one policy with the other, so keep both
                        ci = ci.model_copy(
                            update={"id": f"{child_name}-{pname}-{inst.id}"}
                        )
                    always.append(ci)
                else:
                    keep.append((inst, pname))
            pool[:] = keep

    # Crossover
    locus_choices: dict[str, str] = {}
    crossover_points: list[int] = []
    parent_mask: list[bool] | None = None
    genotype: dict[str, tuple[str, str]] = {}

    if config.locus_key is not None:
        if config.crossover_method != CrossoverMethod.TAGGED:
            # Positional crossover — validate requirements
            if config.locus_registry is None:
                raise ValueError(
                    f"crossover_method={config.crossover_method.value!r} "
                    f"requires a locus_registry"
                )
            (
                inherited,
                from_a,
                from_b,
                locus_choices,
                crossover_points,
                parent_mask,
                genotype,
            ) = _breed_positional(
                eligible_a,
                eligible_b,
                parent_a_name,
                parent_b_name,
                child_name,
                base_tags,
                config,
                seed,
                rng,
            )
        else:
            inherited, from_a, from_b, locus_choices, genotype = _breed_by_locus(
                eligible_a,
                eligible_b,
                parent_a_name,
                parent_b_name,
                child_name,
                base_tags,
                config,
                seed,
                rng,
            )
    else:
        if config.crossover_method != CrossoverMethod.TAGGED:
            raise ValueError(
                f"crossover_method={config.crossover_method.value!r} "
                f"requires locus_key to be set"
            )
        inherited, from_a, from_b = _breed_by_crossover(
            eligible_a,
            eligible_b,
            parent_a_name,
            child_name,
            base_tags,
            config,
            seed,
            rng,
        )

    # Mutation pipeline
    mutated_ids: list[str] = []
    if config.mutator is not None and config.mutation_rate > 0.0:
        mutated: list[Instruction] = []
        for inst in inherited:
            if rng.random() < config.mutation_rate:
                mutant = config.mutator(inst, rng)
                if mutant is not None:
                    mutated.append(mutant)
                    mutated_ids.append(mutant.id)
                else:
                    logger.debug("Lethal mutation dropped instruction %s", inst.id)
                    # Adjust counts
                    if inst.metadata.get("inherited_from") == parent_a_name:
                        from_a -= 1
                    else:
                        from_b -= 1
            else:
                mutated.append(inst)
        inherited = mutated

    # Added after mutation so a lethal mutation cannot drop a policy
    for inst in always:
        if inst.metadata["inherited_from"] == parent_a_name:
            from_a += 1
        else:
            from_b += 1
    inherited = inherited + always

    for inst in inherited:
        child.add(inst)

    return BreedResult(
        child=child,
        child_name=child_name,
        parent_a_name=parent_a_name,
        parent_b_name=parent_b_name,
        persona=persona_inst,
        inherited_count=from_a + from_b,
        from_a_count=from_a,
        from_b_count=from_b,
        skipped_ids=skipped_ids,
        seed_used=seed,
        locus_choices=locus_choices,
        crossover_points=crossover_points,
        parent_mask=parent_mask,
        genotype=genotype,
        mutated_ids=mutated_ids,
    )
