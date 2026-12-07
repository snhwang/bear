"""More active genes: gene markers first, shelter
from weather, hiding behind boulders, and the sneak and sprint trade-offs."""

from __future__ import annotations

import random

import pytest

from bear.models import Instruction, InstructionType, ScopeCondition
from examples.evolutionary_ecosystem.server import brain, gene_engine as ge, sim


def creature(cid="c1", x=3.0, y=5.0, **kw):
    return sim.Creature(id=cid, name=cid.upper(), x=x, y=y, **kw)


def world(*creatures, rocks=(), trees=(), predator=None, weather="mild"):
    w = sim.World()
    for c in creatures:
        w.creatures[c.id] = c
    for i, (x, y) in enumerate(rocks):
        w.items[f"rock_{i + 1}"] = sim.WorldItem(id=f"rock_{i + 1}", type="rock", x=x, y=y)
    for i, (x, y) in enumerate(trees):
        w.items[f"tree_{i + 1}"] = sim.WorldItem(id=f"tree_{i + 1}", type="tree", x=x, y=y)
    if predator is not None:
        w.predator = sim.Predator(x=predator[0], y=predator[1], active=True)
    w.weather = weather
    w.weather_timer = 10_000  # keep the weather fixed during a test
    return w


def gene(content, prompt):
    return Instruction(id="g", type=InstructionType.DIRECTIVE, content=content,
                       scope=ScopeCondition(), metadata={"prompt": prompt})


# --- gene markers first --------------------------------------------------------


def test_a_gene_with_a_behavioral_marker_decides_alone():
    g = gene("Runs uphill from wolves [!flee].", "Predator attack: Runs uphill. Use [!rally].")
    assert brain.decision_text(g) == "Runs uphill from wolves [!flee]."


def test_a_gene_without_one_falls_back_to_its_template():
    g = gene("Reads predators carefully.", "Predator detected: Reads predators. React with [!flee].")
    assert brain.decision_text(g).endswith("React with [!flee].")


def test_mood_and_thought_markers_do_not_count_as_behavior():
    g = gene("Feels calm [!mood(happy)] [!thought(fine)].", "Template [!wander].")
    assert brain.decision_text(g) == "Template [!wander]."


# --- hiding -----------------------------------------------------------------------


def test_hide_marker_heads_for_the_far_side_of_the_nearest_boulder():
    c = creature(x=3.0, y=5.0)
    w = world(c, rocks=[(5.0, 5.0), (15.0, 5.0)], predator=(0.0, 5.0))
    result = brain.markers_to_decision([("hide", None)], c, w, random.Random(0))
    assert result["intent"] == "hiding" and result["hide"]
    assert result["cover_id"] == "rock_1"
    assert result["target_x"] == pytest.approx(5.0 + sim.HIDE_OFFSET)
    assert result["target_y"] == pytest.approx(5.0)


def test_behind_the_boulder_is_hidden_and_beside_it_is_not():
    behind = creature("c1", x=5.7, y=5.0, intent="hiding")
    beside = creature("c2", x=5.0, y=5.9, intent="hiding")
    w = world(behind, beside, rocks=[(5.0, 5.0)], predator=(0.0, 5.0))
    assert sim.is_hidden(behind, w)
    assert not sim.is_hidden(beside, w)


def test_a_predator_close_by_sees_a_hider_anyway():
    c = creature(x=5.7, y=5.0, intent="hiding")
    w = world(c, rocks=[(5.0, 5.0)], predator=(4.4, 5.0))
    assert not sim.is_hidden(c, w)


def test_only_a_hiding_creature_can_be_hidden():
    c = creature(x=5.7, y=5.0, intent="wandering")
    assert not sim.is_hidden(c, world(c, rocks=[(5.0, 5.0)], predator=(0.0, 5.0)))


def test_the_hiding_spot_follows_the_predator():
    c = creature(x=5.7, y=5.0, intent="hiding", cover_id="rock_1")
    w = world(c, rocks=[(5.0, 5.0)], predator=(10.0, 5.0))
    sim._update_hiding(c, w)
    assert c.target["x"] == pytest.approx(5.0 - sim.HIDE_OFFSET)


def test_the_predator_targets_a_visible_creature_over_a_hidden_one():
    hidden = creature("c1", x=5.7, y=5.0, intent="hiding")
    exposed = creature("c2", x=9.0, y=12.0)
    w = world(hidden, exposed, rocks=[(5.0, 5.0)], predator=(0.0, 5.0))
    sim._tick_predator(w, random.Random(0), 0.1)
    assert w.predator.target_id == "c2"


def test_with_everyone_hidden_the_predator_searches_then_gives_up():
    c = creature(x=5.7, y=5.0, intent="hiding")
    w = world(c, rocks=[(5.0, 5.0)], predator=(0.0, 5.0))
    w.predator.last_seen_x, w.predator.last_seen_y = 2.0, 5.0
    sim._tick_predator(w, random.Random(0), 0.5)
    assert w.predator.active and w.predator.target_id is None
    assert w.predator.x > 0.0  # walking toward where it last saw prey
    for _ in range(int(sim.PREDATOR_GIVE_UP / 0.5)):
        sim._tick_predator(w, random.Random(0), 0.5)
    assert not w.predator.active


# --- sneak and sprint ----------------------------------------------------------------


def test_a_sneaking_creature_is_a_less_likely_target():
    sneaking = creature("c1", x=0.0, y=9.0, animation="sneak")
    walking = creature("c2", x=0.0, y=1.0, animation="walk")
    w = world(sneaking, walking, predator=(0.0, 5.0))
    sim._tick_predator(w, random.Random(0), 0.1)
    assert w.predator.target_id == "c2"


# --- freezing -----------------------------------------------------------------------


def test_freeze_stops_a_creature_where_it_is():
    c = creature("c1", animation="walk")
    w = world(c)
    d = brain.markers_to_decision([("approach", "item=tree"), ("freeze", None)], c, w, random.Random(0))
    assert d["freeze"] and d["animation"] == "freeze" and "target_x" not in d
    x, y = c.x, c.y
    c.animation, c.target = "freeze", {"x": x + 3.0, "y": y}
    sim._move_creature(c, w, random.Random(0), 0.5)
    assert (c.x, c.y) == (x, y)


def test_a_frozen_creature_is_a_less_likely_target_than_a_sneaking_one():
    frozen = creature("c1", x=0.0, y=9.0, animation="freeze")    # 4 from the predator
    sneaking = creature("c2", x=0.0, y=0.0, animation="sneak")   # 5 from it
    w = world(frozen, sneaking, predator=(0.0, 5.0))
    sim._tick_predator(w, random.Random(0), 0.1)
    assert w.predator.target_id == "c2"


def test_a_freeze_can_always_be_carried_out_and_a_later_movement_wins():
    c = creature("c1")
    w = world(c)
    agent = brain.CreatureAgent(c.id, retriever=None, llm=None, rng=random.Random(0))
    assert brain.can_carry_out(agent.make_decision("Keeps still [!freeze].", w), w)
    agent.apply_decision(w, agent.make_decision("Keeps still [!freeze], then wanders off [!wander].", w), 0.0)
    assert c.animation == "walk" and c.target is not None
    agent.apply_decision(w, agent.make_decision("Keeps still [!freeze].", w), 0.0)
    assert c.animation == "freeze" and c.target is None


def test_flee_and_rally_need_a_predator_to_be_carried_out():
    c = creature("c1")
    calm = world(c)
    agent = brain.CreatureAgent(c.id, retriever=None, llm=None, rng=random.Random(0))
    for text in ("Stands its ground [!rally].", "Bolts at once [!flee]."):
        assert not brain.can_carry_out(agent.make_decision(text, calm), calm)
        danger = world(c, predator=(6.0, 5.0))
        assert brain.can_carry_out(agent.make_decision(text, danger), danger)


def test_a_gene_that_only_rallies_resolves_only_when_a_predator_is_near():
    corpus = ge.build_corpus("C1", {"personality": "Bold and fearless, never backs down [!rally]."})
    bold = next(iter(corpus))
    c = creature("c1")
    agent = brain.CreatureAgent(c.id, retriever=None, llm=None, rng=random.Random(0))
    assert brain.resolve(bold, brain.CheckState(agent, c, world(c))) is None
    danger = world(c, predator=(6.0, 5.0))
    assert brain.resolve(bold, brain.CheckState(agent, c, danger)) is not None


def test_freeze_is_in_the_marker_table_and_the_vocabulary():
    assert "[!freeze]" in ge.ECOSYSTEM_MARKER_CODE.signatures
    assert "[!freeze]" in ge.ACTION_VOCABULARY


# --- mating desire and the juvenile period ---------------------------------------------


def test_desire_lowers_what_a_creature_needs_to_breed():
    assert not creature("c1", happiness=20.0, energy=20.0).can_breed()
    assert creature("c2", desire="high", happiness=0.0, energy=15.0).can_breed()
    assert creature("c3", desire="medium", happiness=30.0, energy=22.5).can_breed()
    assert not creature("c4", desire="low", happiness=30.0, energy=22.5).can_breed()
    assert creature("c5", desire="low", happiness=40.0, energy=27.5).can_breed()
    assert not creature("c6", desire="high", breed_cooldown=1.0).can_breed()


def test_each_partner_waits_the_cooldown_its_own_desire_sets():
    import asyncio
    eager = creature("c1", desire="high", happiness=60.0, energy=90.0)
    plain = creature("c2", x=4.0, happiness=60.0, energy=90.0)
    w = world(eager, plain)
    w.breed_queue = asyncio.Queue()
    agent = brain.CreatureAgent(eager.id, retriever=None, llm=None, rng=random.Random(0))
    agent.apply_decision(w, agent.make_decision("Courts any partner nearby [!breed(nearest)].", w), 0.0)
    assert w.breed_queue.qsize() == 1
    assert eager.breed_cooldown == pytest.approx(sim.BREED_COOLDOWN * 0.25)
    assert plain.breed_cooldown == pytest.approx(sim.BREED_COOLDOWN)


def test_a_breed_level_both_mates_and_sets_desire():
    eager = ge.build_corpus("X", {"mating": "Very eager to reproduce [!breed(high)]."})
    assert ge.mating_desire(eager) == "high"
    assert any(brain.is_actionable(i) for i in eager)
    c = creature("c1")
    w = world(c)
    for level in ge.DESIRE_LEVELS:
        assert brain.markers_to_decision([("breed", level)], c, w, random.Random(0))["breed_nearest"]
        assert f"[!breed({level})]" in ge.ECOSYSTEM_MARKER_CODE.signatures
    plain = ge.build_corpus("Y", {"mating": "Mates now and then [!breed(nearest)]."})
    assert ge.mating_desire(plain) is None and any(brain.is_actionable(i) for i in plain)


def test_newborns_start_as_juveniles():
    assert sim.World().sim_params["juvenile_period"] == sim.JUVENILE_PERIOD > 0


def test_sprinting_costs_energy():
    walker = creature("c1", animation="walk")
    sprinter = creature("c2", x=8.0, animation="sprint")
    w = world(walker, sprinter)
    sim._metabolism(w)
    used_walking, used_sprinting = 100.0 - walker.energy, 100.0 - sprinter.energy
    assert used_sprinting == pytest.approx(used_walking * sim.SPRINT_COST)


# --- shelter ------------------------------------------------------------------------


def test_a_tree_shelters_and_huddling_helps_only_in_the_cold():
    by_tree = creature("c1", x=2.5, y=2.0)
    alone = creature("c2", x=12.0, y=10.0)
    w = world(by_tree, alone, trees=[(2.0, 2.0)], weather="storm")
    assert sim.shelter_factor(by_tree, w) == pytest.approx(sim.SHELTER_FACTOR)
    assert sim.shelter_factor(alone, w) == 1.0
    partner = creature("c3", x=12.5, y=10.0)
    w.creatures["c3"] = partner
    assert sim.shelter_factor(alone, w) == 1.0  # huddling does nothing in a storm
    w.weather = "cold"
    assert sim.shelter_factor(alone, w) == pytest.approx(sim.HUDDLE_FACTOR)
    assert sim.shelter_factor(by_tree, w) == pytest.approx(sim.SHELTER_FACTOR)


def test_weather_damage_is_cut_by_shelter_and_recorded():
    by_tree = creature("c1", x=2.5, y=2.0)
    alone = creature("c2", x=12.0, y=10.0)
    w = world(by_tree, alone, trees=[(2.0, 2.0)], weather="storm")
    w.sim_params["weather_damage"] = 2.0  # well above the floor
    sim._weather_tick(w, random.Random(0))
    lost_sheltered, lost_open = 100.0 - by_tree.hp, 100.0 - alone.hp
    assert lost_sheltered == pytest.approx(lost_open * sim.SHELTER_FACTOR)
    assert by_tree.weather_damage == pytest.approx(lost_sheltered)
    assert by_tree.sheltered_time > 0 and alone.sheltered_time == 0


def test_weather_trigger_fires_until_the_creature_is_sheltered():
    c = creature(x=12.0, y=10.0)
    w = world(c, trees=[(2.0, 2.0)], weather="storm")
    agent = brain.CreatureAgent(c.id, retriever=None, llm=None, rng=random.Random(0))
    assert agent.determine_trigger(w) == "weather"
    c.x, c.y = 2.5, 2.0
    assert agent.determine_trigger(w) != "weather"
    w.weather = "mild"
    c.x, c.y = 12.0, 10.0
    assert agent.determine_trigger(w) != "weather"


def test_harsh_weather_adds_the_tags_the_climate_templates_use():
    c = creature()
    w = world(c, weather="cold")
    agent = brain.CreatureAgent(c.id, retriever=None, llm=None, rng=random.Random(0))
    tags = agent.build_context(w, "weather").tags
    assert {"weather", "harsh", "cold", "weather:cold"} <= set(tags)
    assert "harsh" in agent.build_query(w, "weather")


def test_climate_templates_supply_no_behavioral_marker():
    for _scope, text, *_ in ge._CORPUS_TEMPLATES["climate_survival"]:
        commands = {cmd for cmd, _ in brain.parse_markers(text)}
        assert not commands - brain.NON_BEHAVIORAL_MARKERS


# --- table, vocabulary and records ------------------------------------------------


def test_hide_is_in_the_table_and_the_vocabulary():
    assert "[!hide]" in ge.ECOSYSTEM_MARKER_CODE.signatures
    assert "[!hide]" in ge.ACTION_VOCABULARY
    assert not any(s.startswith("[!mood(") for s in ge.ECOSYSTEM_MARKER_CODE.signatures)


def test_marker_table_fingerprint_lists_the_table():
    fp = ge.marker_table_fingerprint()
    assert fp["signatures"] == list(ge.ECOSYSTEM_MARKER_CODE.signatures)
    assert len(fp["sha256"]) == 64 and ge.marker_table_fingerprint() == fp


def test_records_carry_hiding_shelter_and_attacks():
    c = creature(hidden_time=3.0, sheltered_time=4.0, weather_damage=1.5, predator_attacks=2)
    record = sim.creature_record(world(c), c, None)
    assert record["cause"] is None
    assert (record["hidden_time"], record["sheltered_time"],
            record["weather_damage"], record["predator_attacks"]) == (3.0, 4.0, 1.5, 2)


# --- genotype logging -----------------------------------------------------------


def test_genotype_lists_both_alleles_of_a_heterozygote():
    from bear import BreedingConfig, CrossoverMethod, breed
    registry = ge._make_locus_registry("diploid_codominant")
    a = ge.build_corpus("Ada", {c: f"Allele A for {c}." for c in ge.GENE_CATEGORIES},
                        dominances={c: 0.9 for c in ge.GENE_CATEGORIES})
    b = ge.build_corpus("Bo", {c: f"Allele B for {c}." for c in ge.GENE_CATEGORIES},
                        dominances={c: 0.2 for c in ge.GENE_CATEGORIES})
    config = BreedingConfig(crossover_rate=0.5, locus_key="gene_category", locus_registry=registry,
                            crossover_method=CrossoverMethod.TAGGED, scope_to_child=False, seed=1)
    child = breed(a, b, "AdaBo", "Ada", "Bo", config=config, custom_persona="AdaBo").child
    alleles = ge.genotype_record(child)["predator_defense"]
    assert sorted(x["text"] for x in alleles) == ["Allele A for predator_defense.",
                                                  "Allele B for predator_defense."]
    assert {x["allele"] for x in alleles} == {"a", "b"}
    assert {x["dominance"] for x in alleles} == {0.9, 0.2}


def test_genotype_of_a_haploid_gene_has_one_unlabelled_allele():
    corpus = ge.build_corpus("Ada", {"predator_defense": "Runs [!flee]."})
    assert ge.genotype_record(corpus) == {"predator_defense": [{
        "allele": None, "id": ge.allele_id("Runs [!flee]."), "text": "Runs [!flee].",
        "conditions": [], "dominance": 1.0, "origin": None}]}  # a founder allele has no origin


# --- provenance ------------------------------------------------------------------


class StubLLM:
    def __init__(self, reply):
        self.reply = reply

    async def generate(self, **kwargs):
        from types import SimpleNamespace
        return SimpleNamespace(content=self.reply)


def breed(ploidy, mutation_rate, reply="A freshly worded gene."):
    import asyncio
    from bear import Config
    from bear.retriever import Embedder
    genes_a = {c: f"Allele A for {c}." for c in ge.GENE_CATEGORIES}
    genes_b = {c: f"Allele B for {c}." for c in ge.GENE_CATEGORIES}
    request = ge.BreedRequest(
        parent_a_genes=genes_a, parent_b_genes=genes_b, parent_a_name="Ada", parent_b_name="Bo",
        parent_a_corpus=ge.build_corpus("Ada", genes_a), parent_b_corpus=ge.build_corpus("Bo", genes_b),
        parent_a_appear=ge.AppearanceParams(), parent_b_appear=ge.AppearanceParams(),
        parent_a_fitness=50.0, parent_b_fitness=50.0, child_name="AdaBo", child_id="c9",
        spawn_x=1.0, spawn_y=1.0, generation=1, mutation_rate=mutation_rate, ploidy=ploidy,
    )
    return asyncio.run(ge.breed_offspring(request, StubLLM(reply), Embedder(model_name="hash"),
                                          random.Random(3), Config(embedding_model="hash")))


@pytest.mark.parametrize("ploidy", ["haploid", "diploid_codominant"])
def test_each_inherited_allele_names_its_parent(ploidy):
    ge.MUTATION_LOG.clear()
    for alleles in ge.genotype_record(breed(ploidy, 0.0).corpus).values():
        for allele in alleles:
            parent = "Ada" if allele["text"].startswith("Allele A") else "Bo"
            assert allele["origin"] == {"op": "inherited", "parent": parent}
            assert allele["id"] == ge.allele_id(allele["text"])
    assert ge.MUTATION_LOG == []


def test_a_mutated_allele_records_what_it_came_from_and_the_mutation_is_logged():
    ge.MUTATION_LOG.clear()
    alleles = [a for loc in ge.genotype_record(breed("haploid", 1.0).corpus).values() for a in loc]
    assert all(a["origin"]["op"] in ("mutated", "spontaneous") for a in alleles)
    assert all(a["origin"]["parent"] in ("Ada", "Bo") for a in alleles)
    assert len(ge.MUTATION_LOG) == len(alleles)
    entry = ge.MUTATION_LOG[0]
    base = {"locus", "op", "marker_mode", "genome", "from", "to", "markers_before", "markers_after"}
    # A conserve-mode rewrite also logs how well each marker fit its new text.
    assert set(entry) == base | ({"placements"} if entry["op"] == "mutated" else set())
    assert entry["genome"] == "real"
    sources = {ge.allele_id(f"Allele {p} for {entry['locus']}.") for p in "AB"}
    assert entry["from"] in sources


def test_offspring_counts_births_and_children_counts_matings():
    mother, father = creature("c1"), creature("c2", x=4.0)
    w = world(mother, father)
    sim.credit_offspring(w, ("c1", "C2"))  # one parent by id, one by name
    sim.credit_offspring(w, ("c1", "gone"))  # a parent no longer alive is skipped
    assert (mother.offspring, father.offspring) == (2, 1)
    record = sim.creature_record(w, mother, None)
    assert record["offspring"] == 2 and record["children"] == mother.children_count


# --- a gated gene decides in a full genome -----------------------------------------------


def full_genome_creature():
    """Every locus filled, so the priority-80 genes compete with the climate gene."""
    from bear import Config, Retriever
    genes = {c: f"An ordinary {c.replace('_', ' ')} gene." for c in ge.GENE_CATEGORIES}
    genes["predator_defense"] = "Runs uphill from any predator [!flee]."
    genes["stealth"] = "Slips into the undergrowth when threatened [!sneak]."
    genes["sensory"] = "Keeps sharp eyes on every horizon [!wander]."
    genes["climate_survival"] = "Seeks shelter under trees when the weather turns [!approach(item=tree)]."
    corpus = ge.build_corpus("C1", {c: ge.with_founder_condition(c, t) for c, t in genes.items()})
    retriever = Retriever(corpus, config=Config(embedding_model="hash"))
    retriever.build_index()
    return sim.Creature(id="c1", name="C1", x=3.0, y=5.0, corpus=corpus, retriever=retriever)


def test_in_harsh_weather_the_climate_gene_decides_even_outside_the_top_results():
    c = full_genome_creature()
    world, copy, trigger = brain._assay_world(c, "storm")
    agent = brain.CreatureAgent(copy.id, c.retriever, None, random.Random(0))
    ctx, query = brain.retrieval_inputs(agent, world, trigger)
    top = c.retriever.retrieve(query=query, context=ctx, top_k=brain.DECISION_TOP_K,
                               threshold=brain.DECISION_THRESHOLD)
    # The situation this guards against: higher-priority genes fill the top results.
    assert not any("weather" in s.instruction.scope.required_tags for s in top)
    assay = brain.common_garden_assay(c)
    assert assay["storm"] == ["[!approach(item=tree)]"]
    assert assay["cold"] == ["[!approach(item=tree)]"]


def test_the_action_log_names_the_gene_that_decided():
    import asyncio
    c = full_genome_creature()
    w = sim.World()
    w.creatures[c.id] = c
    w.weather = "storm"
    w.items["tree_1"] = sim.WorldItem(id="tree_1", type="tree", x=c.x + 5.0, y=c.y)   # reachable, not sheltering
    engine = brain.BrainEngine(world=w, agents={}, llm=None, rng=random.Random(0),
                               bear_config=None, tick_interval=0.5)
    engine.speech = False
    agent = brain.CreatureAgent(c.id, c.retriever, None, random.Random(0))
    decision, _ = asyncio.run(engine._brain_tick(c.id, agent, "weather", 0.0))
    assert agent.last_source.metadata["gene_category"] == "climate_survival"
    assert ge.allele_id(agent.last_source.content) == ge.allele_id(ge.with_founder_condition(
        "climate_survival", "Seeks shelter under trees when the weather turns [!approach(item=tree)]."))
