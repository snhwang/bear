"""Approval queues for proposed behavioral instructions."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass


from bear.models import (
    Instruction,
)

logger = logging.getLogger(__name__)


from bear.synthesis import EvolutionConfig


@dataclass
class PendingInstruction:
    """An instruction awaiting approval."""

    instruction: Instruction
    reason: str
    proposed_at: float
    auto_approved: bool = False


class Gate:
    """Manages instruction approval with configurable policies."""

    def __init__(self, config: EvolutionConfig) -> None:
        self._config = config
        self._pending: dict[str, PendingInstruction] = {}
        self._approved: list[Instruction] = []
        self._rejected: set[str] = set()

    def submit(self, instructions: list[Instruction], reason: str) -> list[Instruction]:
        """Submit instructions for gating. Returns immediately-approved ones."""
        auto_approved: list[Instruction] = []

        for inst in instructions:
            if inst.id in self._rejected:
                continue
            if len(self._pending) >= self._config.max_pending:
                logger.warning(
                    "Pending queue full (%d), skipping %s",
                    self._config.max_pending,
                    inst.id,
                )
                continue

            pending = PendingInstruction(
                instruction=inst,
                reason=reason,
                proposed_at=time.time(),
            )

            if self._should_auto_approve(inst):
                pending.auto_approved = True
                self._approved.append(inst)
                auto_approved.append(inst)
            else:
                self._pending[inst.id] = pending

        return auto_approved

    def _should_auto_approve(self, inst: Instruction) -> bool:
        policy = self._config.gate_policy
        if policy == "auto":
            return True
        elif policy == "threshold":
            return inst.priority <= self._config.auto_approve_below_priority
        else:  # "manual"
            return False

    def approve(self, instruction_id: str) -> Instruction | None:
        pending = self._pending.pop(instruction_id, None)
        if pending:
            self._approved.append(pending.instruction)
            return pending.instruction
        return None

    def reject(self, instruction_id: str) -> bool:
        if instruction_id in self._pending:
            del self._pending[instruction_id]
            self._rejected.add(instruction_id)
            return True
        return False

    def approve_all(self) -> list[Instruction]:
        approved = [p.instruction for p in self._pending.values()]
        self._approved.extend(approved)
        self._pending.clear()
        return approved

    def drain_approved(self) -> list[Instruction]:
        result = list(self._approved)
        self._approved.clear()
        return result

    @property
    def pending_instructions(self) -> list[PendingInstruction]:
        return list(self._pending.values())

    @property
    def pending_count(self) -> int:
        return len(self._pending)
