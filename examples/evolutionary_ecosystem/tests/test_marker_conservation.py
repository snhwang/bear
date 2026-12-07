"""End-to-end conservation tests for the ecosystem's LLM breeding operators.

In conserve mode, blend_gene and mutate_gene show the model a gene's prose with
its markers stripped, and then put each marker the parents carried back at the
clause of the reply that fits it best (design/marker-expression.md). The words
are free and the markers are fixed. These tests drive both operators with a stub
model, so they need no LLM.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_SERVER = Path(__file__).resolve().parents[1] / "server"
if str(_SERVER) not in sys.path:
    sys.path.insert(0, str(_SERVER))

import gene_engine as ge  # noqa: E402

# Two parents carrying the same marker under different triggers: the common
# case once flee has spread through a population.
WOLVES = "When wolves appear, [!flee] uphill."
SHADOW = "At the first shadow, [!flee] into the reeds."
KIN = "Calls its kin together to drive a hunter off [!rally]."


class StubLLM:
    """Stands in for the model and records every prompt it is sent."""

    def __init__(self, reply: str):
        self.reply = reply
        self.prompts: list[str] = []

    async def generate(self, *, system, user, temperature, max_tokens):
        self.prompts.append(user)
        return SimpleNamespace(content=self.reply)


@pytest.fixture(autouse=True)
def _conserve(monkeypatch):
    monkeypatch.setattr(ge, "PRESERVE_MARKERS", True)
    monkeypatch.setattr(ge, "MARKER_MODE", "conserve")


def _blend(reply: str, a: str = WOLVES, b: str = SHADOW) -> tuple[str, StubLLM]:
    llm = StubLLM(reply)
    out = asyncio.run(ge.blend_gene(llm, "predator_defense", a, b))
    return out, llm


def _mutate(reply: str, gene: str = WOLVES) -> str:
    return asyncio.run(ge.mutate_gene(StubLLM(reply), "predator_defense", gene))


def test_the_model_sees_plain_prose():
    _, llm = _blend("You flee.")
    assert "[!" not in llm.prompts[0] and "<<" not in llm.prompts[0]
    assert "uphill" in llm.prompts[0] and "into the reeds" in llm.prompts[0]


def test_a_blend_rewords_freely_and_keeps_each_marker_once():
    out, _ = _blend("A skittish creature that bolts at any shadow.")
    assert out.count("[!flee]") == 1
    assert "skittish" in out and "uphill" not in out


def test_a_blend_carries_the_union_of_distinct_markers():
    out, _ = _blend("A creature that bolts from danger, or calls its kin to fight.", WOLVES, KIN)
    assert out.count("[!flee]") == 1 and out.count("[!rally]") == 1


def test_markers_the_model_writes_are_stripped():
    out, _ = _blend("Danger means [!flee]. At night you [!teleport(den)] and [!rally].")
    assert out.count("[!flee]") == 1
    assert "teleport" not in out and "[!rally]" not in out


def test_mutation_cannot_add_a_marker_through_paraphrase():
    out = _mutate("You also [!rally] your kin.")
    assert "[!rally]" not in out and out.count("[!flee]") == 1


def test_mutation_keeps_the_marker_under_a_destructive_rewrite():
    out = _mutate("A calm creature of the meadow.")
    assert out.count("[!flee]") == 1 and "meadow" in out and "uphill" not in out


def test_an_empty_mutation_leaves_the_allele_unchanged():
    assert _mutate("") == WOLVES


def test_an_empty_blend_places_the_markers_in_both_parents_prose():
    out, _ = _blend("")
    assert out.count("[!flee]") == 1
    assert "uphill" in out and "into the reeds" in out


def test_a_condition_survives_a_rewrite_that_drops_its_sentence():
    gene = ge.with_founder_condition("predator_defense", WOLVES)
    out = _mutate("Scrambles up the nearest slope when a hunter comes.", gene)
    assert ge.gene_conditions(out) == ["danger"] and out.count("[!flee]") == 1


def test_a_mutation_logs_how_well_each_marker_fits_its_new_text():
    ge.MUTATION_LOG.clear()
    out = _mutate("Stands its ground and bites anything that comes close.")
    ge._record_mutation("predator_defense", "mutated", WOLVES, out)
    (placement,) = ge.MUTATION_LOG[-1]["placements"]
    assert placement["marker"] == "[!flee]"
    assert set(placement) == {"marker", "fit", "meaning", "source"}
    assert placement["fit"] == pytest.approx((placement["meaning"] + placement["source"]) / 2, abs=1e-3)
    ge.MUTATION_LOG.clear()
    ge._record_mutation("predator_defense", "spontaneous", WOLVES, "A brand new gene.")
    assert "placements" not in ge.MUTATION_LOG[-1]
