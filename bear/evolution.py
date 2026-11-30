"""Evolution module: observe retrieval patterns and generate new instructions.

Implements the Observe -> Evaluate -> Generate -> Gate -> Write pipeline
that gives BEAR its "Evolution" capability.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Any, Callable


from bear.corpus import Corpus
from bear.logging import RetrievalEvent
from bear.models import (
    Instruction,
    InstructionType,
    CrossoverMethod as CrossoverMethod,
)

logger = logging.getLogger(__name__)


from bear.synthesis import (
    EvolutionConfig as EvolutionConfig,
    Observation as Observation,
    ObservationBuffer as ObservationBuffer,
    EvaluationResult as EvaluationResult,
    evaluate as evaluate,
    _format_allowed_markers_block as _format_allowed_markers_block,
    _format_declarations as _format_declarations,
    _declarations as _declarations,
    generate_with_llm as generate_with_llm,
    generate_from_template as generate_from_template,
    _fix_yaml_inline_lists as _fix_yaml_inline_lists,
    _parse_generated_instructions as _parse_generated_instructions,
    _ensure_tags as _ensure_tags,
)

from bear.genetics.breeding import (
    BreedingConfig as BreedingConfig,
    BreedResult as BreedResult,
    _find_persona_content as _find_persona_content,
    _make_child_instruction as _make_child_instruction,
    _policy_key as _policy_key,
    _eligible_instructions as _eligible_instructions,
    _breed_by_crossover as _breed_by_crossover,
    _locus_dominance as _locus_dominance,
    _meiotic_gamete as _meiotic_gamete,
    _make_diploid_pair as _make_diploid_pair,
    _breed_by_locus as _breed_by_locus,
    _linkage_boundaries as _linkage_boundaries,
    _build_parent_mask as _build_parent_mask,
    _breed_positional as _breed_positional,
    breed as breed,
)

from bear.genetics.expression import (
    express as express,
)

from bear.approval import (
    PendingInstruction as PendingInstruction,
    Gate as Gate,
)


class Evolution:
    """Observe -> Evaluate -> Generate -> Gate -> Write pipeline.

    Subscribes to its own retriever to
    observe what instructions are retrieved and when coverage gaps
    appear.  Periodically evaluates observations and proposes new
    instructions that are gated (auto or manual) before being written
    to the corpus.

    Usage::

        evo = Evolution(retriever, corpus, llm=llm, config=EvolutionConfig())
        evo.start()

        # ... application runs, retrievals happen ...

        evo.tick()   # call periodically; does check + flush when ready

    """

    def __init__(
        self,
        retriever: Any,
        corpus: Corpus,
        llm: Any | None = None,
        config: EvolutionConfig | None = None,
    ) -> None:
        self._retriever = retriever
        self._corpus = corpus
        self._llm = llm
        self._config = config or EvolutionConfig()

        self._buffer = ObservationBuffer(capacity=self._config.observe_window * 3)
        self._gate = Gate(self._config)
        self._counter = 0
        self._last_rebuild: float = 0.0
        self._total_evolved: int = 0
        self._observing: bool = False
        self._evolution_log: list[str] = []
        self._unsubscribe: Callable[[], None] | None = None

    # -- Lifecycle -----------------------------------------------------------

    def start(self) -> None:
        """Begin observing retrieval events."""
        if self._observing:
            return
        self._unsubscribe = self._retriever.subscribe(self._on_event)
        self._observing = True
        self._log("Evolution started — observing retrieval events")

    def stop(self) -> None:
        """Stop observing this retriever without changing other observers."""
        if not self._observing:
            return
        if self._unsubscribe is not None:
            self._unsubscribe()
        self._unsubscribe = None
        self._observing = False
        self._log("Evolution stopped")

    def _on_event(self, event: RetrievalEvent) -> None:
        self._buffer.record(event)

    # -- Core pipeline -------------------------------------------------------

    def _sample_style_examples(self, n: int = 3) -> list[str]:
        """Sample instruction content from the corpus for style context.

        Prefers instructions that contain inline action markers (``[!...]``)
        since these carry the richest style signals.  Falls back to
        directive-type instructions, then any instruction.
        """
        non_evolved = [
            inst for inst in self._corpus if "evolved" not in (inst.tags or [])
        ]
        # Prefer instructions with action markers
        with_markers = [inst for inst in non_evolved if "[!" in inst.content]
        if len(with_markers) >= n:
            pool = with_markers
        else:
            directives = [
                inst for inst in non_evolved if inst.type == InstructionType.DIRECTIVE
            ]
            pool = directives or non_evolved or list(self._corpus)
        sampled = random.sample(pool, min(n, len(pool)))
        return [inst.content.strip().replace("\n", " ") for inst in sampled]

    def check(self) -> EvaluationResult:
        """Evaluate current observations and generate if needed."""
        observations = self._buffer.drain()
        result = evaluate(observations, self._config)

        if not result.should_evolve:
            self._log(f"No evolution needed: {result.reason}")
            return result

        self._log(f"Evolution triggered: {result.reason}")

        existing_ids = [inst.id for inst in self._corpus]

        style_examples = self._sample_style_examples()

        if self._llm is not None:
            try:
                loop = asyncio.new_event_loop()
                try:
                    new_instructions = loop.run_until_complete(
                        generate_with_llm(
                            self._llm,
                            result,
                            existing_ids,
                            self._config,
                            style_examples=style_examples,
                        )
                    )
                finally:
                    loop.close()
            except Exception as e:
                logger.warning("LLM generation failed: %s, using template", e)
                new_instructions = generate_from_template(
                    result, self._config, self._counter
                )
        else:
            new_instructions = generate_from_template(
                result, self._config, self._counter
            )

        self._counter += len(new_instructions)

        if not new_instructions:
            self._log("Generation produced no instructions")
            return result

        auto_approved = self._gate.submit(new_instructions, result.reason)
        self._log(
            f"Generated {len(new_instructions)}, "
            f"auto-approved {len(auto_approved)}, "
            f"pending {self._gate.pending_count}"
        )

        return result

    async def check_async(self) -> EvaluationResult:
        """Async version of check() for use in async contexts."""
        observations = self._buffer.drain()
        result = evaluate(observations, self._config)

        if not result.should_evolve:
            return result

        existing_ids = [inst.id for inst in self._corpus]
        style_examples = self._sample_style_examples()

        if self._llm is not None:
            try:
                new_instructions = await generate_with_llm(
                    self._llm,
                    result,
                    existing_ids,
                    self._config,
                    style_examples=style_examples,
                )
            except Exception as e:
                logger.warning("LLM generation failed: %s, using template", e)
                new_instructions = generate_from_template(
                    result, self._config, self._counter
                )
        else:
            new_instructions = generate_from_template(
                result, self._config, self._counter
            )

        self._counter += len(new_instructions)

        if new_instructions:
            self._gate.submit(new_instructions, result.reason)

        return result

    def flush(self, force: bool = False) -> int:
        """Write approved instructions to corpus and rebuild index.

        Returns the number of instructions written.
        Respects ``batch_size`` and ``rebuild_cooldown`` unless *force*.
        """
        approved = self._gate.drain_approved()
        if not approved:
            return 0

        if not force:
            now = time.time()
            if (
                len(approved) < self._config.batch_size
                and now - self._last_rebuild < self._config.rebuild_cooldown
            ):
                # Put them back
                for inst in approved:
                    self._gate._approved.append(inst)
                return 0

        self._corpus.add_many(approved)
        self._retriever.build_index()
        self._last_rebuild = time.time()
        self._total_evolved += len(approved)

        self._log(
            f"Flushed {len(approved)} instructions to corpus, "
            f"total evolved: {self._total_evolved}"
        )

        return len(approved)

    def tick(self) -> int:
        """Combined check + flush. Call periodically.

        Returns the number of instructions written (0 if none).
        """
        if self._buffer.count >= self._config.observe_window:
            self.check()
        return self.flush()

    # -- Manual gate operations ----------------------------------------------

    def approve(self, instruction_id: str) -> Instruction | None:
        """Manually approve a pending instruction."""
        return self._gate.approve(instruction_id)

    def reject(self, instruction_id: str) -> bool:
        """Manually reject a pending instruction."""
        return self._gate.reject(instruction_id)

    def approve_all(self) -> list[Instruction]:
        """Approve all pending instructions."""
        return self._gate.approve_all()

    @property
    def pending(self) -> list[PendingInstruction]:
        """Instructions awaiting manual approval."""
        return self._gate.pending_instructions

    @property
    def stats(self) -> dict[str, Any]:
        """Evolution statistics."""
        return {
            "observing": self._observing,
            "observations_buffered": self._buffer.count,
            "pending_approval": self._gate.pending_count,
            "total_evolved": self._total_evolved,
            "last_rebuild": self._last_rebuild,
        }

    @property
    def log(self) -> list[str]:
        """Human-readable evolution log."""
        return list(self._evolution_log)

    def _log(self, msg: str) -> None:
        self._evolution_log.append(f"[evolution] {msg}")
        logger.info(msg)
