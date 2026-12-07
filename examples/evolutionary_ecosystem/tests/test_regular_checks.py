"""The regular checks: danger, weather, hunger and breeding, the most urgent of
which decides, and the general check when none fires."""

from __future__ import annotations

import asyncio
import random

import pytest

from bear import Config, Retriever
from examples.evolutionary_ecosystem.server import brain, gene_engine as ge, sim

FLEE = "Runs uphill from any predator [!flee]."
FORAGE = "Digs for roots and berries [!approach(item=food)]."
SHELTER = "Seeks shelter under trees when the weather turns [!approach(item=tree)]."
COURT = "Courts a partner warmly [!breed]."


def creature(cid="c1", x=10.0, energy=90.0):
    """A full genome, so every check competes with high-priority genes."""
    genes = {c: f"An ordinary {c.replace('_', ' ')} gene." for c in ge.GENE_CATEGORIES}
    genes.update(predator_defense=FLEE, foraging=FORAGE, climate_survival=SHELTER, mating=COURT,
                 stealth="Slips into the undergrowth when threatened [!sneak].",
                 sensory="Keeps sharp eyes on every horizon [!wander].")
    corpus = ge.build_corpus(cid.upper(), {c: ge.with_founder_condition(c, t) for c, t in genes.items()})
    retriever = Retriever(corpus, config=Config(embedding_model="hash"))
    retriever.build_index()
    return sim.Creature(id=cid, name=cid.upper(), x=x, y=10.0, corpus=corpus, retriever=retriever,
                        energy=energy, happiness=70.0)


def world(c, *, predator_at=None, weather="mild", resources=True):
    """A world holding ``c``. With ``resources``, a tree, a boulder and food sit far
    away, so an approach or a hide can be carried out."""
    w = sim.World()
    w.creatures[c.id] = c
    w.weather = weather
    if predator_at is not None:
        w.predator = sim.Predator(x=c.x + predator_at, y=c.y, active=True)
    if resources:
        w.items["tree_1"] = sim.WorldItem(id="tree_1", type="tree", x=1.0, y=1.0)
        w.items["rock_1"] = sim.WorldItem(id="rock_1", type="rock", x=19.0, y=1.0)
        w.food.append(sim.FoodItem(x=1.0, y=13.0))
    return w


def agent_for(c):
    return brain.CreatureAgent(c.id, c.retriever, None, random.Random(0))


def urgencies(c, w):
    return brain.check_urgencies(c, w, None, float("inf"))


# --- condition markers ----------------------


def test_founders_carry_their_locus_condition_once():
    genes = asyncio.run(ge.generate_npc_genes(None, random.Random(3)))
    for category, text in genes.items():
        expected = [ge.FOUNDER_CONDITIONS[category][0]] if category in ge.FOUNDER_CONDITIONS else []
        assert ge.gene_conditions(text) == expected, category
        assert ge.with_founder_condition(category, text) == text   # never a second one
    assert set(ge.CHECKS) == {check for check, _ in ge.FOUNDER_CONDITIONS.values()}


def template(category, text, index=0):
    return next(i for i in ge.build_corpus("C1", {category: text})
                if i.metadata["situation_idx"] == index)


def test_a_genes_conditions_decide_which_checks_it_answers():
    answers = brain.CREATURE_CHECKS.answers_of
    assert answers(template("foraging", "Digs [!on(hunger)] [!approach(item=food)].")) == {"hunger"}
    assert answers(template("foraging", "Digs for roots [!approach(item=food)].")) == {"general"}
    assert answers(template("sensory", "Watches [!on(danger)] [!on(weather)].")) == {"danger", "weather"}
    assert answers(template("territorial", "Bites [!on(hunger)].", index=0)) == {"enraged"}
    assert answers(template("sensory", "Watches [!on(nightfall)].")) == {"general"}


def test_conditions_are_not_actions():
    gene = "Digs for roots [!on(hunger)] [!approach(item=food)]."
    assert brain.behavioral_markers(template("foraging", gene)) == ["[!approach(item=food)]"]
    # With no action of its own, the gene acts on its template's default.
    assert brain.decision_text(template("foraging", "Digs for roots [!on(hunger)].")) != "Digs for roots [!on(hunger)]."


def test_a_condition_travels_with_its_allele():
    regulated = ge.with_founder_condition("foraging", "Digs for roots [!approach(item=food)].")
    plain = "Grazes on anything [!approach(item=food)]."
    a = ge.build_corpus("A", {"foraging": regulated})
    b = ge.build_corpus("B", {"foraging": plain})
    seen = set()
    for i in range(20):
        child, _ = asyncio.run(ge.inherit_genome(
            (a, b), ({}, {}), ("A", "B"), f"K{i}",
            recombination="locus", ploidy="haploid", mutation_rate=0.0, llm=None, rng=random.Random(i)))
        gene = next(x for x in child if (x.metadata or {}).get("gene_category") == "foraging")
        checks = brain.CREATURE_CHECKS.answers_of(gene)
        seen.add(frozenset(checks))
        assert checks == ({"hunger"} if gene.content == regulated else {"general"})
    assert seen == {frozenset({"hunger"}), frozenset({"general"})}


def test_conserve_mode_keeps_a_condition_the_rewrite_dropped(monkeypatch):
    class Reply:
        async def generate(self, **kwargs):
            from types import SimpleNamespace
            return SimpleNamespace(content="Scratches about for grubs and seeds.")
    monkeypatch.setattr(ge, "MARKER_MODE", "conserve")
    monkeypatch.setattr(ge, "PRESERVE_MARKERS", True)
    gene = ge.with_founder_condition("foraging", "Digs for roots [!approach(item=food)].")
    mutated = asyncio.run(ge.mutate_gene(Reply(), "foraging", gene))
    assert ge.gene_conditions(mutated) == ["hunger"]


def test_the_marker_table_and_founder_file_know_the_conditions(tmp_path):
    import json
    for check in ge.CHECKS:
        assert f"[!on({check})]" in ge.ECOSYSTEM_MARKER_CODE.signatures
    pool = ge.founder_allele_pool()
    path = tmp_path / "founders.json"
    path.write_text(json.dumps({"alleles": [
        {"text": pool[0]["text"], "interpreted": "Digs when starving [!on(hunger)] [!approach(item=food)]."}]}))
    assert ge.load_founder_alleles(path)[pool[0]["text"]].endswith("[!approach(item=food)].")


def test_genotype_records_list_each_alleles_conditions():
    gene = ge.with_founder_condition("foraging", "Digs for roots [!approach(item=food)].")
    record = ge.genotype_record(ge.build_corpus("A", {"foraging": gene}))
    assert record["foraging"][0]["conditions"] == ["hunger"]


def test_nothing_pressing_fires_no_check():
    c = creature()
    assert urgencies(c, world(c)) == {}


@pytest.mark.parametrize("gap, expected", [(2.0, 1.0), (3.0, 1.0), (5.5, 0.65), (8.0, None)])
def test_danger_rises_as_the_predator_closes(gap, expected):
    c = creature()
    assert urgencies(c, world(c, predator_at=gap)).get("danger") == (
        None if expected is None else pytest.approx(expected))


@pytest.mark.parametrize("energy, expected", [(90.0, None), (50.0, None), (25.0, 0.5), (10.0, 0.8)])
def test_hunger_rises_as_energy_falls(energy, expected):
    c = creature(energy=energy)
    assert urgencies(c, world(c)).get("hunger") == (None if expected is None else pytest.approx(expected))


def test_weather_urgency_depends_on_the_weather_and_shelter():
    c = creature()
    assert urgencies(c, world(c, weather="storm"))["weather"] == pytest.approx(0.7)
    assert urgencies(c, world(c, weather="cold"))["weather"] == pytest.approx(0.5)
    w = world(c, weather="storm")
    w.items["tree_1"] = sim.WorldItem(id="tree_1", type="tree", x=c.x + 0.2, y=c.y)
    assert "weather" not in urgencies(c, w)


@pytest.mark.parametrize("energy, predator_at, weather, trigger", [
    (10.0, 7.0, "mild", "hunger"),      # starving: forages with a distant predator
    (10.0, 2.0, "mild", "predator"),    # but not with a close one
    (30.0, None, "cold", "weather"),    # moderately hungry: shelters from the cold
    (20.0, None, "cold", "hunger"),     # hungrier: forages in the cold
    (20.0, None, "storm", "weather"),   # but shelters from a storm
    (90.0, None, "mild", "idle"),       # nothing pressing: the general check
])
def test_the_most_urgent_check_decides(energy, predator_at, weather, trigger):
    c = creature(energy=energy)
    assert agent_for(c).determine_trigger(world(c, predator_at=predator_at, weather=weather)) == trigger


def test_ties_go_to_the_check_order():
    a, b = creature("c1", x=10.0, energy=30.0), creature("c2", x=11.0)   # hunger 0.4, breeding 0.4
    for c in (a, b):
        c.happiness = 90.0
    w = world(a)
    w.creatures[b.id] = b
    assert list(brain.check_urgencies(a, w, b, 1.0)) == ["hunger", "breeding"]
    c = creature()
    w = world(c, predator_at=2.0, weather="storm")                      # danger 1.0
    w.sim_params["urgency_storm"] = 1.0
    assert list(urgencies(c, w)) == ["danger", "weather"]


def decide(c, w, trigger, *, agent=None):
    engine = brain.BrainEngine(world=w, agents={}, llm=None, rng=random.Random(0),
                               bear_config=None, tick_interval=0.5)
    engine.speech = False
    agent = agent or agent_for(c)
    asyncio.run(engine._brain_tick(c.id, agent, trigger, 0.0))
    return agent.last_source


def test_a_hungry_creature_is_decided_by_its_foraging_gene():
    c = creature(energy=20.0)
    w = world(c)
    assert agent_for(c).determine_trigger(w) == "hunger"
    assert decide(c, w, "hunger").metadata["gene_category"] == "foraging"
    assert brain.common_garden_assay(c)["hungry"] == ["[!approach(item=food)]"]


def test_a_ready_pair_is_decided_by_the_mating_gene():
    a, b = creature("c1", x=10.0), creature("c2", x=11.0)
    for c in (a, b):
        c.happiness = 90.0
    w = world(a)
    w.creatures[b.id] = b
    assert agent_for(a).determine_trigger(w) == "breed"
    assert decide(a, w, "breed").metadata["gene_category"] == "mating"


def test_with_nothing_pressing_a_general_template_decides():
    c = creature()
    assert "general" in brain.CREATURE_CHECKS.answers_of(decide(c, world(c), "idle"))


# --- giving way (design/checks.md, decision 1) ------------------------------------------


def test_with_no_food_in_the_world_the_hunger_check_gives_way():
    c = creature(energy=20.0)
    w = world(c, resources=False)
    agent = agent_for(c)
    assert agent.determine_trigger(w) == "hunger"
    source = decide(c, w, "hunger", agent=agent)
    assert source.metadata["gene_category"] != "foraging"
    assert agent.last_decided == "general"


def test_a_hide_with_no_boulder_gives_way_to_the_next_danger_gene():
    c = creature()
    hide = ge.with_founder_condition("predator_defense", "Ducks behind the nearest rock [!hide].")
    corpus = ge.build_corpus("C1", {**_genes(c), "predator_defense": hide})
    c.corpus = corpus
    c.retriever = Retriever(corpus, config=Config(embedding_model="hash"))
    c.retriever.build_index()
    w = world(c, predator_at=2.0)
    del w.items["rock_1"]
    agent = agent_for(c)
    source = decide(c, w, "predator", agent=agent)
    assert agent.last_decided == "danger" and source.metadata["gene_category"] == "stealth"


def _genes(c):
    """The gene texts a creature was built from, one per locus."""
    out = {}
    for i in c.corpus:
        cat = (i.metadata or {}).get("gene_category")
        if cat:
            out.setdefault(cat, i.content)
    return out


def test_the_action_log_records_every_check_that_fired():
    c = creature(energy=20.0)               # hunger 0.6
    w = world(c, weather="storm")           # weather 0.7, which wins
    engine = brain.BrainEngine(world=w, agents={}, llm=None, rng=random.Random(0),
                               bear_config=None, tick_interval=0.5)
    engine.speech = False
    engine._action_log = []
    engine.agents[c.id] = agent_for(c)
    asyncio.run(engine._tick_all())
    entry = engine._action_log[-1]
    assert entry["trigger"] == "weather" and entry["locus"] == "climate_survival"
    assert entry["decided_by"] == "weather"
    assert entry["checks"]["weather"]["decided"] and not entry["checks"]["hunger"]["decided"]
    checks = entry["checks"]
    assert set(checks) == {"weather", "hunger"}
    assert checks["weather"]["urgency"] == pytest.approx(0.7)
    assert checks["weather"]["locus"] == "climate_survival"
    assert checks["hunger"]["urgency"] == pytest.approx(0.6)
    assert checks["hunger"]["locus"] == "foraging"
    assert checks["hunger"]["markers"] == ["[!approach(item=food)]"]


def test_the_assay_resets_health():
    """A hurt creature is assayed as a healthy one, since below half health two
    more tags enter its situation (0.31% of decisions in the ALife runs)."""
    hurt = creature("c1")
    hurt.hp = 10.0
    for situation in ("predator_near", "idle"):
        _, c, _ = brain._assay_world(hurt, situation)
        assert c.hp == sim.Creature(id="x", name="x", x=0.0, y=0.0).hp
    assert hurt.hp == 10.0
    healthy = creature("c1")
    assert ({s: i.id if i else None for s, i in brain.assay_decisions(hurt).items()}
            == {s: i.id if i else None for s, i in brain.assay_decisions(healthy).items()})


def test_assay_health_keep_restores_the_old_assay(monkeypatch):
    """--assay-health keep assays a creature at the health it has, as the ALife
    runs did, so a creature below half health has the two extra tags."""
    monkeypatch.setattr(brain, "ASSAY_HEALTH", "reset")
    brain.configure_assay_health("keep")
    hurt = creature("c1")
    hurt.hp = 10.0
    w, c, trigger = brain._assay_world(hurt, "idle")
    assert c.hp == 10.0
    agent = brain.CreatureAgent(c.id, c.retriever, None, random.Random(0))
    tags = agent.build_context(w, trigger).tags
    assert "danger" in tags and "survival" in tags
    with pytest.raises(ValueError):
        brain.configure_assay_health("heal")


def test_no_name_enters_the_match_by_default():
    """Names leave the match by default: no gene
    is tagged with a creature's name and a bred creature has no persona entry."""
    assert ge.NAMES_IN_MATCH is False
    a, b = creature("c1"), creature("c2")
    child, _ = asyncio.run(ge.inherit_genome(
        (a.corpus, b.corpus), ({}, {}), ("C1", "C2"), "Kid",
        recombination="locus", ploidy="haploid", mutation_rate=0.0, llm=None, rng=random.Random(1)))
    assert all((i.metadata or {}).get("gene_category") for i in child)
    assert not any({"C1", "C2", "Kid"} & set(i.tags) for i in [*a.corpus, *b.corpus, *child])


def test_retrieval_0_3_turns_on_every_later_restore_switch(monkeypatch):
    """--retrieval 0.3 must bring back all of bear 0.3's retrieval. Every
    Config.restore_* switch the library has, except restore_below_threshold
    (fixed before 0.3, so off in the ALife runs), is one a later release added,
    and a new one must join RETRIEVAL_0_3 or the ALife runs stop reproducing."""
    later = {name for name in Config.model_fields
             if name.startswith("restore_") and name != "restore_below_threshold"}
    assert set(ge.RETRIEVAL_0_3) == later and all(ge.RETRIEVAL_0_3.values())
    monkeypatch.setattr(ge, "RETRIEVAL", "current")
    assert ge.retrieval_settings() == {}
    ge.configure_retrieval("0.3")
    config = Config(embedding_model="hash", **ge.retrieval_settings())
    assert all(getattr(config, name) for name in later)
    assert not config.restore_below_threshold
    with pytest.raises(ValueError):
        ge.configure_retrieval("0.4")


def test_only_a_genes_templates_decide(monkeypatch):
    # The persona entry exists only with names in the match.
    monkeypatch.setattr(ge, "NAMES_IN_MATCH", True)
    a, b = creature("c1"), creature("c2")
    child, _ = asyncio.run(ge.inherit_genome(
        (a.corpus, b.corpus), ({}, {}), ("C1", "C2"), "Kid",
        recombination="locus", ploidy="haploid", mutation_rate=0.0, llm=None, rng=random.Random(1)))
    persona = [i for i in child if not (i.metadata or {}).get("gene_category")]
    assert persona and not any(brain.is_actionable(i) for i in persona)
    retriever = Retriever(child, config=Config(embedding_model="hash"))
    retriever.build_index()
    kid = sim.Creature(id="k", name="Kid", x=10.0, y=10.0, corpus=child, retriever=retriever)
    state = brain.CheckState(agent_for(kid), kid, world(kid))
    found = brain.CREATURE_CHECKS.candidates(retriever, state, brain.CREATURE_CHECKS.general)
    assert found and all(s.instruction.metadata.get("gene_category") for s in found)
