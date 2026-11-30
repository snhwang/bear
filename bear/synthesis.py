"""Instruction coverage evaluation and governed synthesis."""

from __future__ import annotations

import logging
import re
import time
import uuid
from collections import Counter, deque
from dataclasses import dataclass, field
from typing import Any

import yaml
from pydantic import BaseModel, Field

from bear.corpus import _parse_instruction
from bear.logging import RetrievalEvent
from bear.models import (
    Instruction,
    InstructionType,
    ScopeCondition,
)

logger = logging.getLogger(__name__)


class EvolutionConfig(BaseModel):
    """Configuration for the evolution pipeline."""

    # Observe
    observe_window: int = Field(default=10, ge=1)

    # Evaluate
    coverage_gap_threshold: float = Field(default=0.3, ge=0.0, le=1.0)
    pattern_threshold: int = Field(default=3, ge=1)
    low_similarity_trigger: float = Field(
        default=0.3,
        description="Fraction of observations with low similarity that triggers evolution",
    )

    # Generate
    max_evolved_priority: int = Field(default=40, ge=0, le=100)
    evolved_tag: str = "evolved"
    generation_tags: list[str] = Field(
        default_factory=lambda: ["auto-generated"],
    )
    max_pending: int = Field(default=20, ge=1)
    id_prefix: str = "evo"
    allowed_markers: list[str] | None = Field(
        default=None,
        description=(
            "Application-declared list of valid inline action-marker signatures, "
            "e.g. ['[!flee]', '[!approach(nearest|id=X|item=food)]']. BEAR itself "
            "has no intrinsic actions; markers only mean something when the host "
            "application implements a handler for them. When this list is set, "
            "synthesis is constrained to exactly these markers so generated "
            "instructions never reference actions the application cannot execute. "
            "When None, the marker vocabulary is inferred from style examples "
            "(best-effort) and may include markers the application does not implement."
        ),
    )
    recurrences: dict[str, str] | None = Field(
        default=None,
        description=(
            "Application-declared vocabulary for how often a generated instruction "
            "acts again once its goal is met, as name to meaning, e.g. "
            "{'each_time': 'once each time its event happens', 'always': 'whenever "
            "it applies'}. When set, each instruction must declare one as "
            "'recurs', recorded in metadata['recurs'], or None when it names none "
            "of them. BEAR relays the meanings and never reads them "
            "(design/declared-instructions.md)."
        ),
    )
    lifetimes: dict[str, str] | None = Field(
        default=None,
        description=(
            "Application-declared vocabulary for how long a generated instruction "
            "stays with its owner, as name to meaning. When set, each instruction "
            "must declare one as 'lasts', recorded in metadata['lasts']. The "
            "application turns it into a half-life (design/declared-instructions.md)."
        ),
    )

    # Gate
    gate_policy: str = Field(
        default="auto",
        pattern="^(auto|manual|threshold)$",
    )
    auto_approve_below_priority: int = Field(default=30, ge=0, le=100)

    # Write
    batch_size: int = Field(default=5, ge=1)
    rebuild_cooldown: float = Field(default=60.0, ge=0.0)


# ---------------------------------------------------------------------------
# Observation
# ---------------------------------------------------------------------------


@dataclass
class Observation:
    """A single observed retrieval event."""

    query: str
    top_similarity: float
    instruction_ids: list[str]
    response: str
    timestamp: float
    metadata: dict = field(default_factory=dict)


class ObservationBuffer:
    """Ring buffer of recent retrieval observations."""

    def __init__(self, capacity: int = 100) -> None:
        self._buffer: deque[Observation] = deque(maxlen=capacity)

    def record(self, event: RetrievalEvent) -> None:
        top_sim = max((s.similarity for s in event.instructions), default=0.0)
        self._buffer.append(
            Observation(
                query=event.query,
                top_similarity=top_sim,
                instruction_ids=[s.id for s in event.instructions],
                response=event.response,
                timestamp=time.time(),
                metadata=event.metadata,
            )
        )

    @property
    def count(self) -> int:
        return len(self._buffer)

    def drain(self) -> list[Observation]:
        result = list(self._buffer)
        self._buffer.clear()
        return result

    def coverage_gaps(self, threshold: float) -> list[Observation]:
        return [o for o in self._buffer if o.top_similarity < threshold]

    def recurring_patterns(self, min_count: int) -> dict[str, int]:
        words: Counter[str] = Counter()
        for obs in self._buffer:
            for word in obs.query.lower().split():
                if len(word) > 3:
                    words[word] += 1
        return {w: c for w, c in words.items() if c >= min_count}


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------


@dataclass
class EvaluationResult:
    """Output of the evaluate step."""

    should_evolve: bool
    reason: str
    coverage_gaps: list[Observation]
    recurring_terms: dict[str, int]
    low_similarity_ratio: float


def evaluate(
    observations: list[Observation],
    config: EvolutionConfig,
) -> EvaluationResult:
    """Assess whether evolution should happen based on observations."""
    if len(observations) < config.observe_window:
        return EvaluationResult(
            should_evolve=False,
            reason=f"Not enough observations ({len(observations)}/{config.observe_window})",
            coverage_gaps=[],
            recurring_terms={},
            low_similarity_ratio=0.0,
        )

    gaps = [o for o in observations if o.top_similarity < config.coverage_gap_threshold]
    low_ratio = len(gaps) / len(observations) if observations else 0.0

    recurring: dict[str, int] = {}
    words: Counter[str] = Counter()
    for obs in gaps:
        for word in obs.query.lower().split():
            if len(word) > 3:
                words[word] += 1
    recurring = {w: c for w, c in words.items() if c >= config.pattern_threshold}

    should = low_ratio > config.low_similarity_trigger or len(recurring) > 0
    reason = f"Low-similarity ratio: {low_ratio:.1%}, recurring gaps: {len(recurring)}"

    return EvaluationResult(
        should_evolve=should,
        reason=reason,
        coverage_gaps=gaps,
        recurring_terms=recurring,
        low_similarity_ratio=low_ratio,
    )


# ---------------------------------------------------------------------------
# Generation
# ---------------------------------------------------------------------------

_GENERATION_PROMPT = """\
You are a behavioral instruction designer for a retrieval-augmented system.

Based on the following observations about queries that got poor retrieval \
results, generate new behavioral instructions in YAML format.

Coverage gaps (queries with low similarity):
{gaps}

Recurring uncovered terms:
{terms}

Existing instruction IDs for reference:
{existing_ids}
{style_section}
Generate 1-3 new instructions. Each must have:
- id: starting with "{id_prefix}-"
- type: one of constraint, persona, protocol, directive, fallback
- priority: between 10 and {max_priority}
- content: clear behavioral guidance that matches the style of existing \
instructions{style_hint}
- tags: a YAML list including "{evolved_tag}" and any relevant domain tags. \
Use square-bracket syntax, e.g. tags: ["evolved", "weather", "crisis"]{declarations}

Output valid YAML under an "instructions:" key. Only output the YAML, \
no explanation."""


def _format_allowed_markers_block(allowed_markers: list[str]) -> str:
    """Render an application-declared action-marker allow-list into a prompt
    section that constrains generation to exactly those markers.

    Each entry is a marker signature shown verbatim to the model, e.g.
    ``"[!flee]"`` or ``"[!approach(nearest|id=X|item=food)]"``. BEAR does not
    interpret the signatures; it only relays them, so the action vocabulary
    stays owned by the host application.
    """
    listing = "\n".join(f"  {sig}" for sig in allowed_markers)
    return (
        "\nThe ONLY valid inline action markers are listed below. Use markers "
        "ONLY from this list, written exactly as shown. Do not invent new marker "
        "names, and do not add arguments to markers shown without one:\n"
        f"{listing}\n"
        "Embed one or two appropriate markers in the content of each generated "
        "instruction.\n"
    )


def _format_declarations(
    config: EvolutionConfig,
    sources: list[tuple[str, str]] | None,
) -> str:
    """The fields a generated instruction declares about itself, appended to
    the list of fields each must have. Empty when nothing is asked, so the
    prompt is then exactly what it was before declarations existed.

    *sources* are the observations an instruction may answer, numbered for
    the model, which cites them by number in ``about``. Numbers rather than
    ids, since a model copies a short number more reliably than an id, and
    the parser maps them back (:func:`_declarations`).
    """
    parts: list[str] = []
    if sources is not None:
        parts.append(
            "\n- about: a YAML list of the numbers of the observations below that "
            "it answers, e.g. about: [2, 5], or about: [] if it is a general rule "
            "that answers none of them"
        )
    if config.recurrences:
        listing = "\n".join(
            f"    {name}: {meaning}" for name, meaning in config.recurrences.items()
        )
        parts.append(
            "\n- recurs: how often it acts again once carried out, exactly one of:\n"
            f"{listing}"
        )
    if config.lifetimes:
        listing = "\n".join(
            f"    {name}: {meaning}" for name, meaning in config.lifetimes.items()
        )
        parts.append(
            f"\n- lasts: how long it stays with the agent, exactly one of:\n{listing}"
        )
    if sources is not None:
        numbered = "\n".join(
            f"  [{n}] {text}" for n, (_, text) in enumerate(sources, start=1)
        )
        parts.append(
            f"\n\nObservations an instruction may answer:\n{numbered or '  (none)'}"
        )
    return "".join(parts)


def _declarations(
    raw: dict,
    config: EvolutionConfig,
    sources: list[tuple[str, str]] | None,
) -> dict[str, Any]:
    """What a generated instruction declared, checked against what was asked.

    ``about`` becomes the ids of the cited observations, in the order cited,
    with numbers out of range dropped. It is None when the model wrote no
    ``about`` at all, and an empty list when it cited none, so an application
    can tell a general rule from an omission. ``recurs`` and ``lasts`` are
    kept only when they name an entry of their vocabulary, and are None
    otherwise. A field that was not asked for is not recorded.
    """
    out: dict[str, Any] = {}
    if sources is not None:
        cited = raw.get("about")
        if cited is None:
            out["about"] = None
        else:
            if not isinstance(cited, list):
                cited = [cited]
            ids: list[str] = []
            for c in cited:
                match = re.fullmatch(r"\s*\[?\s*(\d+)\s*\]?\s*", str(c))
                if not match:
                    continue
                n = int(match.group(1))
                if 1 <= n <= len(sources) and sources[n - 1][0] not in ids:
                    ids.append(sources[n - 1][0])
            out["about"] = ids
    if config.recurrences:
        named = str(raw.get("recurs") or "").strip()
        out["recurs"] = named if named in config.recurrences else None
    if config.lifetimes:
        named = str(raw.get("lasts") or "").strip()
        out["lasts"] = named if named in config.lifetimes else None
    return out


async def generate_with_llm(
    llm: Any,
    evaluation: EvaluationResult,
    existing_ids: list[str],
    config: EvolutionConfig,
    style_examples: list[str] | None = None,
    sources: list[tuple[str, str]] | None = None,
) -> list[Instruction]:
    """Use LLM to propose new instructions based on evaluation.

    Args:
        style_examples: Sample instruction content strings from the corpus.
            When provided, the LLM is shown these examples so that evolved
            instructions match the corpus style (e.g. inline action markers).
        sources: The observations a generated instruction may answer, as
            (id, text) pairs. When given, each instruction declares which it
            answers, recorded as their ids in ``metadata["about"]``. With
            ``config.recurrences`` and ``config.lifetimes`` it also declares
            how it recurs and how long it lasts
            (``design/declared-instructions.md``).

    When ``config.allowed_markers`` is set, generation is constrained to that
    application-declared marker set (see :class:`EvolutionConfig`); otherwise
    the marker vocabulary is inferred from ``style_examples`` (best-effort).
    """
    gaps_text = "\n".join(
        f'  - query: "{o.query}" (similarity: {o.top_similarity:.2f})'
        for o in evaluation.coverage_gaps[:10]
    )
    terms_text = "\n".join(
        f'  - "{term}" (appeared {count} times)'
        for term, count in evaluation.recurring_terms.items()
    )

    # Build style context from corpus examples
    style_section = ""
    style_hint = ""
    if style_examples:
        examples_text = "\n".join(
            f"  {i + 1}. {ex}" for i, ex in enumerate(style_examples)
        )
        style_section = (
            f"\nExisting instruction style examples (match this style):\n"
            f"{examples_text}\n"
        )

    if config.allowed_markers:
        # The host application has declared exactly which action markers it
        # implements. Constrain generation to that set so evolved instructions
        # only reference actions the application can actually execute.
        style_section += _format_allowed_markers_block(config.allowed_markers)
        style_hint = (
            " with embedded inline action markers chosen only from the allowed list"
        )
    elif style_examples:
        # No explicit allow-list: infer the marker vocabulary from the examples
        # (best-effort; may include markers the application does not implement).
        import re as _re

        markers = sorted(
            {
                m.group(0)
                for ex in style_examples
                for m in _re.finditer(r"\[!(\w+)\([^)]*\)\]", ex)
            }
        )
        marker_names = (
            sorted(
                {
                    m.group(1)
                    for ex in style_examples
                    for m in _re.finditer(r"\[!\(?\w+\)", ex)
                }
            )
            if not markers
            else sorted(
                {
                    m.group(1)
                    for ex in style_examples
                    for m in _re.finditer(r"\[!(\w+)", ex)
                }
            )
        )
        if marker_names:
            style_section += (
                f"\nThese instructions use inline action markers with the syntax "
                f"[!action(param)]. Available markers: "
                f"{', '.join(f'[!{n}(...)]' for n in marker_names)}. "
                f"Embed appropriate markers in the content of generated "
                f"instructions.\n"
            )
            style_hint = " with embedded inline action markers like [!action(param)]"
    # endif marker vocabulary

    prompt = _GENERATION_PROMPT.format(
        gaps=gaps_text or "  (none)",
        terms=terms_text or "  (none)",
        existing_ids=", ".join(existing_ids[:30]),
        id_prefix=config.id_prefix,
        max_priority=config.max_evolved_priority,
        evolved_tag=config.evolved_tag,
        style_section=style_section,
        style_hint=style_hint,
        declarations=_format_declarations(config, sources),
    )

    response = await llm.generate(
        system="You generate YAML behavioral instructions.",
        user=prompt,
        temperature=0.4,
    )

    return _parse_generated_instructions(response.content, config, sources=sources)


def generate_from_template(
    evaluation: EvaluationResult,
    config: EvolutionConfig,
    counter: int,
) -> list[Instruction]:
    """Template-based fallback when no LLM is available."""
    instructions: list[Instruction] = []

    for i, gap in enumerate(evaluation.coverage_gaps[:3]):
        inst_id = f"{config.id_prefix}-gap-{counter + i}-{uuid.uuid4().hex[:6]}"
        terms = [w for w in gap.query.lower().split() if len(w) > 3]
        tag_terms = terms[:3]

        trigger = [re.escape(t) for t in terms[:2]] if terms else []
        instructions.append(
            Instruction(
                id=inst_id,
                type=InstructionType.DIRECTIVE,
                priority=min(config.max_evolved_priority, 30),
                content=(
                    f"When asked about topics related to: {gap.query}\n"
                    f"Provide relevant, helpful guidance. "
                    f"Key topics: {', '.join(terms) if terms else gap.query}."
                ),
                tags=[config.evolved_tag] + config.generation_tags + tag_terms,
                scope=ScopeCondition(
                    trigger_patterns=trigger,
                ),
                metadata={
                    "evolved_from": "template",
                    "source_query": gap.query,
                    "source_similarity": gap.top_similarity,
                },
            )
        )

    return instructions


def _fix_yaml_inline_lists(text: str) -> str:
    """Fix malformed YAML where list fields use bare comma-separated values.

    LLMs sometimes produce lines like:
        tags: "evolved", crisis, weather
    which is invalid YAML. Convert these to proper YAML list syntax:
        tags: ["evolved", "crisis", "weather"]
    """
    _LIST_FIELDS = {
        "tags",
        "conflicts_with",
        "requires",
        "supersedes",
        "user_roles",
        "task_types",
        "domains",
        "trigger_patterns",
        "session_phase",
        "required_tags",
    }
    fixed_lines: list[str] = []
    for line in text.split("\n"):
        stripped = line.lstrip()
        for field in _LIST_FIELDS:
            prefix = f"{field}:"
            if stripped.startswith(prefix):
                value = stripped[len(prefix) :].strip()
                # Already a proper YAML list (block or flow)?
                if not value or value.startswith("[") or value.startswith("-"):
                    break
                # Bare comma-separated values → flow list
                items = [
                    item.strip().strip('"').strip("'")
                    for item in value.split(",")
                    if item.strip()
                ]
                indent = line[: len(line) - len(stripped)]
                line = f"{indent}{field}: [{', '.join(f'{i!r}' for i in items)}]"
                break
        fixed_lines.append(line)
    return "\n".join(fixed_lines)


def _parse_generated_instructions(
    yaml_text: str,
    config: EvolutionConfig,
    sources: list[tuple[str, str]] | None = None,
) -> list[Instruction]:
    """Parse LLM YAML output into validated Instructions, with whatever each
    declared about itself (:func:`_declarations`) in its metadata."""
    text = yaml_text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text
    if text.endswith("```"):
        text = text.rsplit("```", 1)[0]

    # Fix common LLM YAML mistakes before parsing
    text = _fix_yaml_inline_lists(text)

    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as e:
        logger.warning("Failed to parse evolved YAML: %s", e)
        return []

    if not data or "instructions" not in data:
        return []

    raw_items = data["instructions"]
    if not isinstance(raw_items, list):
        logger.warning("Expected instructions list, got %s", type(raw_items).__name__)
        return []

    instructions: list[Instruction] = []
    for item in raw_items:
        if not isinstance(item, dict):
            logger.debug("Skipping non-dict instruction item: %s", type(item).__name__)
            continue
        try:
            inst = _parse_instruction(item)
            # Enforce constraints
            inst = inst.model_copy(
                update={
                    "priority": min(inst.priority, config.max_evolved_priority),
                    "tags": _ensure_tags(inst.tags, config),
                    "metadata": {
                        **inst.metadata,
                        "evolved": True,
                        **_declarations(item, config, sources),
                    },
                }
            )
            instructions.append(inst)
        except Exception as e:
            logger.warning("Failed to parse evolved instruction: %s", e)

    return instructions


def _ensure_tags(tags: list[str], config: EvolutionConfig) -> list[str]:
    result = list(tags)
    if config.evolved_tag not in result:
        result.append(config.evolved_tag)
    for t in config.generation_tags:
        if t not in result:
            result.append(t)
    return result
