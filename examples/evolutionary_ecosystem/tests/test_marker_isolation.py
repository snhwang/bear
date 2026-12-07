"""Controls that isolate the genes' markers: fixed physiology, the spontaneous share of mutations, template
defaults and founder draws, plus death causes and the rewrites' sampling
(section 10)."""

from __future__ import annotations

import asyncio
import random
from argparse import Namespace
from types import SimpleNamespace

import pytest

from bear import Config, Retriever
from bear.retriever import Embedder
from examples.evolutionary_ecosystem.server import brain, gene_engine as ge, sim

HASH = Embedder(model_name="hash")
CONFIG = Config(embedding_model="hash")
PROBES = list(sim.PHYSIOLOGY_PROBES.values())


def creature_with(genes, cid="c1"):
    """A creature whose genes carry their loci's founder conditions."""
    corpus = ge.build_corpus(cid.upper(), {c: ge.with_founder_condition(c, t) for c, t in genes.items()})
    retriever = Retriever(corpus, config=CONFIG)
    retriever._embedder = HASH
    retriever.build_index()
    return sim.Creature(id=cid, name=cid.upper(), x=3.0, y=5.0, corpus=corpus, retriever=retriever)


@pytest.fixture
def controls_reset():
    yield
    sim.configure_physiology(None)
    ge.configure_spontaneous_fraction(0.3)
    brain.configure_template_defaults(True)
    ge.configure_founder_draw("locus")
    ge.configure_rewrite_sampling()


# --- physiology ----------------------------------------------------------------------


def test_fixed_physiology_gives_every_creature_the_same_values(controls_reset):
    a = creature_with({"foraging": "Digs for roots and grubs [!approach(item=food)]."}, "a")
    b = creature_with({"stealth": "Lies flat in long grass until danger passes [!hide]."}, "b")
    genetic = [(a.bear_strength(q, t), b.bear_strength(q, t)) for q, t in PROBES]
    assert any(x != y for x, y in genetic)

    fixed = ge.founder_physiology(HASH, CONFIG, PROBES)
    sim.configure_physiology(fixed)
    for c in (a, b):
        sim.apply_physiology(c)
        assert [c.bear_strength(q, t) for q, t in PROBES] == [fixed.strengths[q] for q, _ in PROBES]
        assert c.stats.to_dict() == fixed.stats.to_dict()
        assert c.skills.speed_base == fixed.speed_base
        assert not (c.skills.can_roll or c.skills.can_sneak or c.skills.bounce_gait or c.skills.tight_circle)


def test_fixed_physiology_depends_on_the_founder_pool_alone():
    first = ge.founder_physiology(HASH, CONFIG, PROBES)
    again = ge.founder_physiology(HASH, CONFIG, PROBES)
    assert first.to_dict() == again.to_dict()
    assert set(first.strengths) == {q for q, _ in PROBES}


def test_genetic_physiology_leaves_creatures_their_own_values(controls_reset):
    c = creature_with({"foraging": "Digs for roots and grubs [!approach(item=food)]."})
    c.stats = ge.EntityStats(speed=0.9)
    sim.apply_physiology(c)
    assert c.stats.speed == 0.9


# --- spontaneous mutations -----------------------------------------------------------


def _mutation_ops(monkeypatch, fraction):
    ops = []

    async def rewrite(llm, locus, text):
        ops.append("mutated")
        return text + " Changed."

    async def spontaneous(llm, locus):
        ops.append("spontaneous")
        return "A new allele [!wander]."

    monkeypatch.setattr(ge, "mutate_gene", rewrite)
    monkeypatch.setattr(ge, "spontaneous_gene", spontaneous)
    ge.configure_spontaneous_fraction(fraction)
    corpus = ge.build_corpus("X", {
        "foraging": "Digs for roots and grubs [!approach(item=food)].",
        "stealth": "Lies flat in long grass [!hide].",
        "sensory": "Keeps sharp eyes on every horizon [!wander].",
    })
    for seed in range(5):
        asyncio.run(ge._mutate_corpus(corpus, "gene_category", 1.0, None, random.Random(seed)))
    return ops


def test_at_spontaneous_fraction_zero_every_mutation_is_a_rewrite(monkeypatch, controls_reset):
    assert set(_mutation_ops(monkeypatch, 0.0)) == {"mutated"}
    assert set(_mutation_ops(monkeypatch, 1.0)) == {"spontaneous"}


def test_the_spontaneous_fraction_must_be_a_share():
    with pytest.raises(ValueError):
        ge.configure_spontaneous_fraction(1.5)


# --- template defaults ---------------------------------------------------------------


def test_without_template_defaults_a_gene_with_no_marker_cannot_act(controls_reset):
    c = creature_with({
        "predator_defense": "Runs uphill from any predator.",
        "stealth": "Lies flat in long grass until danger passes [!hide].",
    })
    predator = [i for i in c.corpus if i.metadata.get("gene_category") == "predator_defense"]
    assert any(brain.is_actionable(i) for i in predator)   # the template's [!flee]

    brain.configure_template_defaults(False)
    assert not any(brain.is_actionable(i) for i in predator)
    deciding = brain.assay_decisions(c)["predator_near"]
    assert deciding is not None and deciding.metadata["gene_category"] == "stealth"


def test_the_rage_template_acts_without_template_defaults(controls_reset):
    c = creature_with({"territorial": "Guards a patch of ground near the rocks."})
    rage = [i for i in c.corpus if (i.metadata or {}).get("rage")]
    brain.configure_template_defaults(False)
    assert rage and "[!challenge(nearest)]" in brain.decision_text(rage[0])
    others = [i for i in c.corpus if i.metadata.get("gene_category") == "territorial" and i not in rage]
    assert others and not any(brain.is_actionable(i) for i in others)


# --- founder draws -------------------------------------------------------------------


def _archetypes_matching(genes):
    """The gene-bank archetypes a founder's non-mating loci could all have come from."""
    bank = ge._get_gene_bank()
    return [i for i, archetype in enumerate(bank)
            if all(genes[cat] == ge._founder(archetype.get(cat, ""), cat)
                   for cat in ge.GENE_CATEGORIES if cat != "mating")]


def test_locus_founders_mix_archetypes_and_archetype_founders_do_not(controls_reset):
    ge.configure_founder_draw("archetype")
    whole = [asyncio.run(ge.generate_npc_genes(None, random.Random(s))) for s in range(10)]
    assert all(_archetypes_matching(g) for g in whole)

    ge.configure_founder_draw("locus")
    mixed = [asyncio.run(ge.generate_npc_genes(None, random.Random(s))) for s in range(10)]
    assert not any(_archetypes_matching(g) for g in mixed)
    assert all(set(g) == set(ge.GENE_CATEGORIES) for g in mixed)


def test_the_seed_alone_decides_the_founders(monkeypatch):
    """The world runs while founders are made. Draws from the shared stream in
    between, which the model's latency decides, must not change the founders."""
    from examples.evolutionary_ecosystem.server import app

    def found(interleaved):
        made = []
        monkeypatch.setattr(app, "rng", random.Random(1))
        monkeypatch.setattr(app, "founder_rng", random.Random("founders-1"))
        monkeypatch.setattr(app, "shadow_rng", None)
        monkeypatch.setattr(app, "world", sim.World())
        monkeypatch.setattr(app, "brain_engine", SimpleNamespace(agents={}))
        monkeypatch.setattr(app, "_make_retriever", lambda corpus: None)
        monkeypatch.setattr(app, "CreatureAgent", lambda *args: None)

        async def name(llm, genes, rng=None):
            for _ in range(interleaved):   # the simulation, drawing while the model names it
                app.rng.random()
            return "Pip"

        async def make(cid, genes, name, embedder, bear_config, rng, **kwargs):
            made.append((genes, rng.random()))
            return SimpleNamespace(name=name, corpus=None, appearance=SimpleNamespace(body_radius=1.0, primary_hue=0.0),
                                   skills=SimpleNamespace(speed_base=1.0))

        monkeypatch.setattr(app, "generate_creature_name", name)
        monkeypatch.setattr(app, "_make_creature", make)
        for _ in range(4):
            assert asyncio.run(app._add_one_creature())
        return made

    assert found(0) == found(17)


def test_the_world_waits_for_every_founder(monkeypatch):
    """No tick runs and no mating starts until the last founder exists."""
    from examples.evolutionary_ecosystem.server import app
    monkeypatch.setattr(app, "world", sim.World())
    paused_while_made = []

    async def add():
        paused_while_made.append(app.world.paused)
        return True

    monkeypatch.setattr(app, "_add_one_creature", add)
    asyncio.run(app._populate(5))
    assert paused_while_made == [True] * 5
    assert app.world.paused is False


def test_archetype_founders_draw_as_founders_did_before(controls_reset):
    ge.configure_founder_draw("archetype")
    rng = random.Random(3)
    base = ge._get_gene_bank()[random.Random(3).choice(range(len(ge._get_gene_bank())))]
    genes = asyncio.run(ge.generate_npc_genes(None, rng))
    assert genes["foraging"] == ge._founder(base["foraging"], "foraging")


# --- the runner's checks -------------------------------------------------------------


def _args(**changes):
    args = dict(headless=False, physiology="genetic", spontaneous_fraction=0.3,
                template_defaults="on", founder_draw="locus")
    args.update(changes)
    return Namespace(**args)


def test_template_defaults_off_needs_a_founder_file(monkeypatch):
    from examples.evolutionary_ecosystem.server import app
    monkeypatch.delenv("BEAR_FOUNDER_ALLELES", raising=False)
    with pytest.raises(SystemExit):
        app._check_controls(_args(template_defaults="off"))
    monkeypatch.setenv("BEAR_FOUNDER_ALLELES", "founders.json")
    app._check_controls(_args(template_defaults="off"))


def test_headless_refuses_any_control_but_its_default():
    from examples.evolutionary_ecosystem.server import app
    app._check_controls(_args(headless=True))
    for change in ({"physiology": "fixed"}, {"spontaneous_fraction": 0.0},
                   {"founder_draw": "archetype"}):
        with pytest.raises(SystemExit):
            app._check_controls(_args(headless=True, **change))
    with pytest.raises(SystemExit):
        app._check_controls(_args(spontaneous_fraction=-0.1))


def test_the_sampling_flags_are_checked():
    from examples.evolutionary_ecosystem.server import app
    app._check_controls(_args(top_p=0.95, top_k=20))
    app._check_controls(_args(headless=True, top_p=0.95, top_k=20))
    for bad in ({"top_p": 0.0}, {"top_p": 1.5}, {"top_k": 0}):
        with pytest.raises(SystemExit):
            app._check_controls(_args(**bad))


# --- rewrite sampling ----------------------------------------------------------------


class _Recorder:
    """Stands in for the model and records every call's keyword arguments."""

    def __init__(self):
        self.calls = []

    async def generate(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(content="Bolts uphill when a hunter comes.")


def test_the_rewrites_send_the_configured_sampling(monkeypatch, controls_reset):
    monkeypatch.setattr(ge, "MARKER_MODE", "conserve")
    monkeypatch.setattr(ge, "PRESERVE_MARKERS", True)
    gene = "When a hunter appears, [!flee] uphill."
    llm = _Recorder()
    asyncio.run(ge.mutate_gene(llm, "predator_defense", gene))
    assert "top_p" not in llm.calls[0] and "top_k" not in llm.calls[0]

    ge.configure_rewrite_sampling(top_p=0.95, top_k=20)
    asyncio.run(ge.mutate_gene(llm, "predator_defense", gene))
    asyncio.run(ge.blend_gene(llm, "predator_defense", gene, gene))
    asyncio.run(ge.spontaneous_gene(llm, "predator_defense"))
    assert len(llm.calls) == 4
    for call in llm.calls[1:]:
        assert (call["top_p"], call["top_k"]) == (0.95, 20)
    # Each call keeps its own temperature.
    assert [call["temperature"] for call in llm.calls[1:]] == [0.9, 0.8, 1.0]


def test_the_sampling_must_be_in_range(controls_reset):
    for bad in ({"top_p": 0.0}, {"top_p": 1.5}, {"top_k": 0}):
        with pytest.raises(ValueError):
            ge.configure_rewrite_sampling(**bad)
    ge.configure_rewrite_sampling(top_k=20)
    assert ge.REWRITE_SAMPLING == {"top_k": 20}


# --- death causes --------------------------------------------------------------------


def test_a_death_is_named_by_the_last_harm_to_the_pool_that_ran_out():
    c = sim.Creature(id="c", name="C", x=1.0, y=1.0)
    c.last_hp_harm, c.last_vitality_harm = "weather", "predator"
    c.hp = 0.0
    assert sim.death_cause(c) == "weather"
    c.vitality = 0.0
    assert sim.death_cause(c) == "predator"
