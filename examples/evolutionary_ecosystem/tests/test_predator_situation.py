"""The predator's two situations: what each says and how it is gated (since 0.6.2),
and --predator-situation 0.6.1, which restores the texts and tags of 0.6.1."""

from __future__ import annotations

from argparse import Namespace
import asyncio

import pytest

from bear import Config, Retriever
from examples.evolutionary_ecosystem.analysis import crosses
from examples.evolutionary_ecosystem.server import brain, gene_engine as ge, sim

QUESTION = " Do I flee, hide, freeze, or rally others to defend?"
SITUATION_TAGS = {"predator_near", "predator_far", "flee", "rally"}
FLEE = "Runs uphill from any predator [!flee]."


@pytest.fixture
def situation(monkeypatch):
    """Set the predator situation for one test. It is restored afterwards."""
    monkeypatch.setattr(ge, "PREDATOR_SITUATION", ge.PREDATOR_SITUATION)
    return ge.configure_predator_situation


def creature_with(genes, cid="c1"):
    corpus = ge.build_corpus(cid.upper(), {c: ge.with_founder_condition(c, t) for c, t in genes.items()})
    retriever = Retriever(corpus, config=Config(embedding_model="hash"))
    retriever.build_index()
    return sim.Creature(id=cid, name=cid.upper(), x=3.0, y=5.0, corpus=corpus, retriever=retriever)


def predator_inputs(c, gap):
    """The context and query of a predator decision with the predator ``gap`` away."""
    w = sim.World()
    w.creatures[c.id] = c
    w.predator = sim.Predator(x=c.x + gap, y=c.y, active=True)
    agent = brain.CreatureAgent(c.id, retriever=c.retriever, llm=None, rng=None)
    return agent.build_context(w, "predator"), agent.build_query(w, "predator")


@pytest.mark.parametrize("mode, gap, tag, text", [
    ("current", 2.0, "predator_near", "A predator is attacking, right beside me."),
    ("current", 6.0, "predator_far", "A predator is approaching, still some distance away."),
    ("0.6.1", 2.0, "rally", "A predator is attacking at close range!"),
    ("0.6.1", 6.0, "flee", "A predator is attacking near!"),
])
def test_each_situation_has_its_text_and_tag(situation, mode, gap, tag, text):
    situation(mode)
    ctx, query = predator_inputs(creature_with({"predator_defense": FLEE}), gap)
    assert query.startswith(text + QUESTION)
    assert [t for t in ctx.tags if t in SITUATION_TAGS] == [tag]


def test_near_ends_at_the_drive_off_range(situation):
    situation("current")
    c = creature_with({"predator_defense": FLEE})
    inside, _ = predator_inputs(c, sim.PREDATOR_DRIVE_OFF_RANGE - 0.01)
    edge, _ = predator_inputs(c, sim.PREDATOR_DRIVE_OFF_RANGE)
    assert "predator_near" in inside.tags and "predator_far" in edge.tags


@pytest.mark.parametrize("mode, far, near", [("current", "predator_far", "predator_near"),
                                              ("0.6.1", "flee", "rally")])
def test_the_two_gated_copies_carry_the_situation_tags(situation, mode, far, near):
    situation(mode)
    haploid = ge.build_corpus("A", {"predator_defense": FLEE})
    rally = {"predator_defense": "Stands firm [!rally]."}
    diploid = ge._build_diploid_corpus("A", rally, {"predator_defense": FLEE}, rally,
                                       ge._make_locus_registry("diploid_codominant"))
    for corpus in (haploid, diploid):
        copies = {}
        for inst in corpus:
            if inst.metadata["gene_category"] == "predator_defense":
                copies.setdefault(inst.metadata["situation_idx"], []).append(inst)
        assert all(list(i.scope.required_tags) == [far] and far in i.tags for i in copies[0])
        assert all(list(i.scope.required_tags) == [near] and near in i.tags for i in copies[1])
        assert all(not i.scope.required_tags and not SITUATION_TAGS & set(i.tags) for i in copies[2])


def test_only_the_two_gated_copies_differ_between_modes(situation):
    genes = {cat: f"A plain {cat} gene." for cat in ge.BEHAVIOR_CATEGORIES}

    def dump(mode):
        situation(mode)
        return {i.id: (list(i.tags), list(i.scope.tags), list(i.scope.required_tags), i.content,
                       i.metadata["prompt"]) for i in ge.build_corpus("A", genes)}

    current, old = dump("current"), dump("0.6.1")
    assert current.keys() == old.keys()
    assert {k for k in current if current[k] != old[k]} == {"A-predator_defense-0", "A-predator_defense-1"}


@pytest.mark.parametrize("trigger", ["weather", "hunger", "breed", "idle", "enraged"])
def test_other_situations_are_the_same_in_both_modes(situation, trigger):
    c = creature_with({"predator_defense": FLEE})
    w = sim.World()
    w.creatures[c.id] = c
    w.weather = "storm"
    agent = brain.CreatureAgent(c.id, retriever=c.retriever, llm=None, rng=None)
    seen = []
    for mode in ("current", "0.6.1"):
        situation(mode)
        ctx = agent.build_context(w, trigger)
        seen.append((list(ctx.tags), agent.build_query(w, trigger)))
    assert seen[0] == seen[1]


@pytest.mark.parametrize("mode", ["current", "0.6.1"])
@pytest.mark.parametrize("gap, gated", [(2.0, 1), (6.0, 0)])
def test_each_situation_reaches_its_own_gated_copy(situation, mode, gap, gated):
    situation(mode)
    c = creature_with({"predator_defense": FLEE})
    ctx, query = predator_inputs(c, gap)
    found = {s.instruction.metadata["situation_idx"]
             for s in c.retriever.retrieve(query=query, context=ctx, top_k=100, threshold=-1.0)
             if s.instruction.metadata.get("gene_category") == "predator_defense"}
    assert found == {gated, 2}


@pytest.mark.parametrize("mode, word", [("current", "appears"), ("0.6.1", "is near")])
def test_the_predator_loci_founder_sentence(situation, mode, word):
    situation(mode)
    for category in ("predator_defense", "stealth"):
        text = ge.with_founder_condition(category, "Watches the tree line.")
        assert text == f"Watches the tree line. It acts on this when a predator {word} [!on(danger)]."
    # The other loci and an allele with its own condition are the same in both modes.
    assert ge.with_founder_condition("foraging", "Digs.") == "Digs. It acts on this when hungry [!on(hunger)]."
    own = "Freezes when sensing danger [!freeze] [!on(danger)]."
    assert ge.with_founder_condition("predator_defense", own) == own


def test_an_unknown_predator_situation_is_refused():
    with pytest.raises(ValueError):
        ge.configure_predator_situation("0.6.0")


@pytest.mark.parametrize("mode", ["current", "0.6.1"])
def test_crosses_takes_the_option_and_records_it(situation, mode):
    situation("current")
    args = Namespace(seed=1, background_seed=0, n_f2=4, max_pairs=1, embedding_model="hash",
                     physiology="genetic", predator_situation=mode)
    result = asyncio.run(crosses.main_async(args))
    assert result["metadata"]["predator_situation"] == mode == ge.PREDATOR_SITUATION
