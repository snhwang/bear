"""Interpret mode: markers are expressed from meaning, never copied from parents.

The operators run against a stub model and an embedding interpreter over a stub
embedder, so these tests need no LLM and download nothing.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

_SERVER = Path(__file__).resolve().parents[1] / "server"
if str(_SERVER) not in sys.path:
    sys.path.insert(0, str(_SERVER))

import gene_engine as ge  # noqa: E402

from bear.marker_code import CachedInterpreter, EmbeddingInterpreter, MarkerCode  # noqa: E402
from bear.markers import marker_names, parse_actions  # noqa: E402

WOLVES = "When wolves appear, [!flee] uphill."
SHADOW = "At the first shadow, [!flee] into the reeds."

# flee -> (2, 0), food -> (0, 2), counted by the keyword embedder below
TEST_CODE = MarkerCode.from_dict({
    "[!flee]": "run away and escape",
    "[!approach(item=food)]": "go and eat food",
})


class KeywordEmbedder:
    groups = (("flee", "run", "escape"), ("food", "eat", "graze"))

    def embed(self, texts, is_query=False):
        return np.array(
            [[sum(t.lower().count(w) for w in g) for g in self.groups] for t in texts],
            dtype=np.float32,
        )


class StubLLM:
    def __init__(self, reply: str):
        self.reply = reply
        self.prompts: list[str] = []

    async def generate(self, *, system, user, temperature, max_tokens):
        self.prompts.append(user)
        return SimpleNamespace(content=self.reply)


@pytest.fixture
def interpret_mode(monkeypatch):
    monkeypatch.setattr(ge, "MARKER_MODE", "interpret")
    ge.configure_marker_interpreter(EmbeddingInterpreter(TEST_CODE, KeywordEmbedder(), radius=0.5))
    yield
    ge.configure_marker_interpreter(None)


def run(coro):
    return asyncio.run(coro)


# --- operators --------------------------------------------------------------


def test_blend_never_unions_the_parents_markers(interpret_mode):
    llm = StubLLM("When danger comes, you run away uphill.")
    out = run(ge.blend_gene(llm, "predator_defense", WOLVES, SHADOW))
    # conserve mode would carry both parents' flee units. Interpret expresses one.
    assert out.count("[!flee]") == 1
    assert out == "When danger comes, you run away uphill [!flee]."


def test_the_model_sees_no_markers(interpret_mode):
    llm = StubLLM("You run away.")
    run(ge.blend_gene(llm, "predator_defense", WOLVES, SHADOW))
    run(ge.mutate_gene(llm, "predator_defense", WOLVES))
    assert all("[!" not in prompt for prompt in llm.prompts)


def test_mutation_that_drifts_from_the_meaning_loses_the_marker(interpret_mode):
    out = run(ge.mutate_gene(StubLLM("You nap calmly in the sun."), "predator_defense", WOLVES))
    assert out == "You nap calmly in the sun."


def test_mutation_that_keeps_the_meaning_keeps_the_marker(interpret_mode):
    out = run(ge.mutate_gene(StubLLM("When wolves appear, you run uphill."), "predator_defense", WOLVES))
    assert out == "When wolves appear, you run uphill [!flee]."


def test_empty_mutation_leaves_the_allele_unchanged(interpret_mode):
    assert run(ge.mutate_gene(StubLLM(""), "predator_defense", WOLVES)) == WOLVES


def test_empty_blend_expresses_both_parents_together(interpret_mode):
    a = "You run from hawks."
    b = "You graze on food."
    out = run(ge.blend_gene(StubLLM(""), "foraging", a, b))
    assert out == "You run from hawks [!flee]. You graze on food [!approach(item=food)]."


def test_spontaneous_gene_is_expressed_from_meaning(interpret_mode):
    llm = StubLLM("You [!teleport] run away from hawks.")
    out = run(ge.spontaneous_gene(llm, "predator_defense"))
    assert out == "You run away from hawks [!flee]."


def test_interpret_mode_without_an_interpreter_fails_loudly(monkeypatch):
    monkeypatch.setattr(ge, "MARKER_MODE", "interpret")
    ge.configure_marker_interpreter(None)
    with pytest.raises(RuntimeError):
        run(ge.mutate_gene(StubLLM("You run."), "predator_defense", WOLVES))


# --- configuration -------------------------------------------------------------


@pytest.mark.parametrize("environ, mode", [
    ({}, "conserve"),
    ({"BEAR_PRESERVE_MARKERS": "0"}, "free"),
    ({"BEAR_MARKER_MODE": "interpret"}, "interpret"),
    ({"BEAR_MARKER_MODE": " Free "}, "free"),
    ({"BEAR_MARKER_MODE": "conserve", "BEAR_PRESERVE_MARKERS": "0"}, "conserve"),
])
def test_marker_mode_resolution(environ, mode):
    assert ge.resolve_marker_mode(environ) == mode


def test_unknown_marker_mode_is_rejected():
    with pytest.raises(ValueError):
        ge.resolve_marker_mode({"BEAR_MARKER_MODE": "sometimes"})


def test_embedding_interpreter_requires_a_radius():
    with pytest.raises(RuntimeError):
        ge.build_marker_interpreter(KeywordEmbedder(), None, environ={})


def test_built_interpreter_is_cached():
    interp = ge.build_marker_interpreter(KeywordEmbedder(), None, environ={"BEAR_MARKER_RADIUS": "0.5"})
    assert isinstance(interp, CachedInterpreter)
    assert interp.inner.code == ge.ECOSYSTEM_MARKER_CODE


def test_scramble_seed_shuffles_the_code():
    interp = ge.build_marker_interpreter(
        KeywordEmbedder(), None,
        environ={"BEAR_MARKER_RADIUS": "0.5", "BEAR_MARKER_SCRAMBLE": "11"},
    )
    assert interp.inner.code == ge.ECOSYSTEM_MARKER_CODE.shuffled(11)


def test_llm_interpreter_can_be_selected():
    interp = ge.build_marker_interpreter(None, StubLLM(""), environ={"BEAR_MARKER_INTERPRETER": "llm"})
    assert type(interp.inner).__name__ == "LLMInterpreter"
    assert interp.inner.generate_kwargs == {"thinking": False, "reasoning_fallback": False}


def test_challenge_is_described_as_attacking_kin_not_predators():
    entry = dict((m.signature, m) for m in ge.ECOSYSTEM_MARKER_CODE.meanings)
    assert any("predator" in phrase for phrase in entry["[!challenge(nearest)]"].excludes)
    assert any("predator" in phrase for phrase in entry["[!rally]"].includes)


def test_scramble_keeps_descriptions_with_their_meanings():
    code = ge.ECOSYSTEM_MARKER_CODE
    by_meaning = {m.meaning: m for m in code.meanings}
    for moved in code.shuffled(11).meanings:
        source = by_meaning[moved.meaning]
        assert (moved.includes, moved.excludes) == (source.includes, source.excludes)


def test_entailment_interpreter_can_be_selected():
    interp = ge.build_marker_interpreter(None, None, environ={"BEAR_MARKER_INTERPRETER": "entailment"})
    assert type(interp.inner).__name__ == "EntailmentInterpreter"
    assert interp.inner.threshold == 0.5


def test_entailment_threshold_comes_from_the_environment():
    interp = ge.build_marker_interpreter(
        None, None,
        environ={"BEAR_MARKER_INTERPRETER": "entailment", "BEAR_MARKER_THRESHOLD": "0.7"},
    )
    assert interp.inner.threshold == pytest.approx(0.7)


def test_unknown_interpreter_is_rejected():
    with pytest.raises(ValueError):
        ge.build_marker_interpreter(None, None, environ={"BEAR_MARKER_INTERPRETER": "oracle"})


def test_ecosystem_code_stays_within_the_action_vocabulary():
    code_names = {m.name for sig in ge.ECOSYSTEM_MARKER_CODE.signatures for m in parse_actions(sig)}
    assert code_names <= marker_names(ge.ACTION_VOCABULARY)
