"""Controls and assays for the ALife rerun:
fixed-context expression and the common-garden assay."""

from __future__ import annotations

import pytest

from bear import Config, Retriever
from examples.evolutionary_ecosystem.server import brain, gene_engine as ge, sim


def creature_with(genes, cid="c1"):
    """A creature whose genes carry their loci's founder conditions."""
    corpus = ge.build_corpus(cid.upper(), {c: ge.with_founder_condition(c, t) for c, t in genes.items()})
    retriever = Retriever(corpus, config=Config(embedding_model="hash"))
    retriever.build_index()
    return sim.Creature(id=cid, name=cid.upper(), x=3.0, y=5.0, corpus=corpus, retriever=retriever)


# --- expression mode -----------------------------------------------------------------


def test_expression_mode_defaults_to_situational_and_rejects_unknowns():
    assert brain.resolve_expression_mode({}) == "situational"
    assert brain.resolve_expression_mode({"BEAR_EXPRESSION": " Fixed "}) == "fixed"
    with pytest.raises(ValueError):
        brain.resolve_expression_mode({"BEAR_EXPRESSION": "sometimes"})


def test_fixed_expression_retrieves_the_same_way_in_every_situation(monkeypatch):
    c = creature_with({"predator_defense": "Runs uphill from any predator [!flee].",
                       "mating": "Courts a mate warmly [!breed]."})
    w = sim.World()
    w.creatures[c.id] = c
    agent = brain.CreatureAgent(c.id, retriever=c.retriever, llm=None, rng=None)
    monkeypatch.setattr(brain, "EXPRESSION_MODE", "fixed")
    near, far = sim.Predator(x=c.x + 2.0, y=c.y, active=True), sim.Predator(x=c.x + 6.0, y=c.y, active=True)
    w.predator = near
    a = brain.retrieval_inputs(agent, w, "predator")
    w.predator = far
    b = brain.retrieval_inputs(agent, w, "predator")
    assert a[1] == b[1] == brain.FIXED_QUERY and a[0].tags == b[0].tags
    # Every template of the check stays eligible, so a fixed creature can still breed.
    breed_ctx, _ = brain.retrieval_inputs(agent, w, "breed")
    assert "breed" in breed_ctx.tags
    monkeypatch.setattr(brain, "EXPRESSION_MODE", "situational")
    w.weather = "storm"
    assert "harsh" in brain.retrieval_inputs(agent, w, "weather")[1]


def test_a_decision_retrieves_only_among_its_checks_templates():
    c = creature_with({"predator_defense": "Runs uphill from any predator [!flee].",
                       "foraging": "Digs for roots when hungry [!approach(item=food)].",
                       "sensory": "Keeps sharp eyes on every horizon [!wander]."})
    w = sim.World()
    w.creatures[c.id] = c
    state = brain.CheckState(brain.CreatureAgent(c.id, c.retriever, None, None), c, w)
    for check in ("danger", "hunger", "general"):
        found = brain.CREATURE_CHECKS.candidates(c.retriever, state, brain.CHECK_BY_NAME[check])
        assert found and all(check in brain.CREATURE_CHECKS.answers_of(s.instruction) for s in found)


# --- the common-garden assay ------------------------------------------------------------


def test_assay_covers_every_situation_with_the_genes_markers():
    c = creature_with({"predator_defense": "Runs uphill from any predator [!flee]."})
    assay = brain.common_garden_assay(c)
    assert set(assay) == set(brain.ASSAY_SITUATIONS)
    assert assay["predator_near"] == ["[!flee]"] and assay["predator_far"] == ["[!flee]"]


def test_assay_leaves_mood_and_thought_out():
    c = creature_with({"predator_defense": "Runs uphill [!flee] [!mood(cautious)] [!thought(run)]."})
    assert brain.common_garden_assay(c)["predator_near"] == ["[!flee]"]


def test_assay_does_not_move_or_change_the_creature():
    c = creature_with({"predator_defense": "Runs uphill [!flee]."})
    before = (c.x, c.y, c.energy, c.happiness, c.intent)
    brain.common_garden_assay(c)
    assert (c.x, c.y, c.energy, c.happiness, c.intent) == before


def test_a_creature_without_a_retriever_has_no_assay():
    assert brain.common_garden_assay(sim.Creature(id="c1", name="C1", x=0.0, y=0.0)) == {}


def test_records_carry_the_assay_once():
    c = creature_with({"predator_defense": "Runs uphill [!flee]."})
    w = sim.World()
    w.creatures[c.id] = c
    record = sim.creature_record(w, c, None)
    assert record["assay"]["predator_near"] == ["[!flee]"]
    assert c.assay is record["assay"]  # computed once and kept


# --- population ceiling and the language model ----------------------------------------


def crowd(n, cap):
    w = sim.World()
    w.sim_params["max_population"] = cap
    for i in range(n):
        c = sim.Creature(id=f"c{i}", name=f"C{i}", x=1.0 + i * 0.01, y=1.0)
        w.creatures[c.id] = c
    return w


@pytest.mark.parametrize("n, expected", [(10, 1.0), (60, 1.0), (80, 0.5), (99, 0.15), (100, 0.0)])
def test_density_factor_tapers_mating_toward_the_ceiling(n, expected):
    assert sim.density_factor(crowd(n, 100)) == pytest.approx(expected, abs=0.01)


def test_at_the_ceiling_a_ready_pair_does_not_mate():
    import asyncio
    import random
    w = crowd(2, 2)  # already at the ceiling
    w.breed_queue = asyncio.Queue()
    a, b = w.creatures["c0"], w.creatures["c1"]
    for c in (a, b):
        c.happiness, c.energy = 90.0, 90.0
    agent = brain.CreatureAgent(a.id, retriever=None, llm=None, rng=random.Random(0))
    agent.apply_decision(w, brain.CreatureDecision(breed_nearest=True), 0.0)
    assert a.children_count == 0 and w.breed_queue.empty()
    w.sim_params["max_population"] = 50  # room again
    agent.apply_decision(w, brain.CreatureDecision(breed_nearest=True), 0.0)
    assert a.children_count == 1 and not w.breed_queue.empty()


# --- predator pressure by epoch -----


def test_predator_bloom_brings_the_predator_back_sooner():
    from examples.evolutionary_ecosystem.server.epochs import EPOCHS
    w = sim.World()
    w.epoch = EPOCHS[0]
    base = sim.predator_return_interval(w)
    w.epoch = next(e for e in EPOCHS if e.name == "predator_bloom")
    assert sim.predator_return_interval(w) == pytest.approx(0.4 * base)


def test_entering_bloom_brings_a_return_forward_and_leaving_never_pushes_one_back():
    from examples.evolutionary_ecosystem.server.epochs import EPOCHS, EPOCH_DURATION_TICKS
    bloom = [e.name for e in EPOCHS].index("predator_bloom")
    w = sim.World()
    w.predator = sim.Predator(x=0.0, y=0.0, active=False)
    w.epoch_index, w.epoch = bloom - 1, EPOCHS[bloom - 1]
    w.t = 100.0
    w.predator.spawn_at = 100.0 + 150.0
    w.epoch_timer = EPOCH_DURATION_TICKS - 1
    sim._epoch_check(w)
    assert w.epoch.name == "predator_bloom"
    assert w.predator.spawn_at == pytest.approx(100.0 + 0.4 * 150.0)
    w.predator.spawn_at = 120.0
    w.epoch_timer = EPOCH_DURATION_TICKS - 1
    sim._epoch_check(w)
    assert w.epoch.name != "predator_bloom" and w.predator.spawn_at == 120.0


# --- tuning parameters from the command line (section 7) ---------------------------


def test_sim_param_sets_known_parameters_and_refuses_the_rest():
    from examples.evolutionary_ecosystem.server import app
    assert app._parse_sim_params(["metabolism=0.03", "predator_damage=25"]) == {
        "metabolism": 0.03, "predator_damage": 25.0}
    assert app._parse_sim_params(None) == {}
    for bad in (["nonsense=1"], ["metabolism"], ["metabolism=fast"], ["max_population=10"]):
        with pytest.raises(SystemExit):
            app._parse_sim_params(bad)


def test_starvation_damage_and_food_energy_come_from_sim_params():
    starving = sim.Creature(id="c1", name="C1", x=1.0, y=1.0, energy=0.0)
    w = sim.World()
    w.creatures[starving.id] = starving
    w.sim_params["starvation_damage"] = 0.0
    hp = starving.hp
    sim._metabolism(w)
    assert starving.hp == hp
    w.sim_params["starvation_damage"] = 4.0
    sim._metabolism(w)
    assert starving.hp < hp

    eater = sim.Creature(id="c2", name="C2", x=5.0, y=5.0, energy=10.0)
    w2 = sim.World()
    w2.creatures[eater.id] = eater
    w2.sim_params["food_energy"] = 0.0
    w2.food = [sim.FoodItem(x=5.0, y=5.0)]
    sim._food_pickup(w2)
    assert eater.energy == 10.0 and not w2.food


# --- queries without names or numbers, and their hash (section 8) ------------------


def _pair_world():
    a = sim.Creature(id="a1", name="Pippin", x=3.0, y=5.0, energy=40.0, happiness=55.0)
    b = sim.Creature(id="b1", name="Bramble", x=4.0, y=5.0)
    w = sim.World()
    w.creatures.update({a.id: a, b.id: b})
    w.predator = sim.Predator(x=5.0, y=5.0, active=True)
    return a, w, brain.CreatureAgent(a.id, retriever=None, llm=None, rng=None)


def test_queries_carry_no_names_or_numbers():
    import re
    a, w, agent = _pair_world()
    for trigger in ("greeting", "happy_pair", "chat", "other_nearby", "enraged", "breed",
                    "weather", "hunger", "predator", "idle"):
        query = agent.build_query(w, trigger)
        assert not re.search(r"\d", query), (trigger, query)
        assert "Bramble" not in query and "Pippin" not in query, (trigger, query)
    assert "Bramble" in agent.build_speech_prompt(w, "greeting")


def test_a_query_repeats_within_a_band_and_changes_across_bands():
    a, w, agent = _pair_world()
    hungry = agent.build_query(w, "hunger")
    a.energy = 30.0
    assert agent.build_query(w, "hunger") == hungry and "hungry" in hungry
    a.energy = 10.0
    assert "starving" in agent.build_query(w, "hunger")
    close = agent.build_query(w, "predator")
    w.predator.x = 9.0
    near = agent.build_query(w, "predator")
    assert "right beside me" in close and "still some distance away" in near
    w.predator.x = 9.5
    assert agent.build_query(w, "predator") == near


def test_each_check_records_a_hash_of_the_query_it_asked():
    from bear.checks import CheckAnswer
    a, w, agent = _pair_world()
    state = brain.CheckState(agent, a, w)
    for name, check in (("danger", brain.CHECK_BY_NAME["danger"]),
                        ("hunger", brain.CHECK_BY_NAME["hunger"]),
                        ("general", brain.CREATURE_CHECKS.general)):
        query, _ = check.ask(state)
        assert state.queries[name] == query
    record = brain.answer_record(CheckAnswer(check="danger", urgency=0.5), state.queries["danger"])
    assert record["query"] == ge.allele_id(state.queries["danger"])
    assert brain.answer_record(CheckAnswer(check="danger", urgency=0.5))["query"] is None


def test_predator_driveoff_count_and_speed_come_from_sim_params():
    import random
    w = sim.World()
    p = sim.Predator(x=5.0, y=5.0, active=True)
    p.spawn_time = -100.0
    w.predator = p
    for i in range(3):
        c = sim.Creature(id=f"r{i}", name=f"R{i}", x=5.5 + 0.5 * i, y=5.5)
        c.intent = "rallying"
        w.creatures[c.id] = c
    w.sim_params["predator_driveoff_count"] = 5
    sim._tick_predator(w, random.Random(0), 0.1)
    assert p.active
    w.sim_params["predator_driveoff_count"] = 3
    sim._tick_predator(w, random.Random(0), 0.1)
    assert not p.active and p.driven_off

    w2 = sim.World()
    c = sim.Creature(id="c", name="C", x=15.0, y=5.0)
    w2.creatures[c.id] = c
    p2 = sim.Predator(x=2.0, y=5.0, active=True)
    p2.spawn_time = 0.0
    w2.predator = p2
    w2.sim_params["predator_speed"] = 0.0
    sim._tick_predator(w2, random.Random(0), 0.5)
    assert (p2.x, p2.y) == (2.0, 5.0)


# --- the predator log (section 9) -------------------------------------------------


def test_a_visit_the_rally_ends_is_logged_as_driven_off():
    import random
    w = sim.World()
    p = sim.Predator(x=5.0, y=5.0, active=True, spawn_time=-100.0, visit_epoch="abundance")
    w.predator = p
    for i in range(3):
        c = sim.Creature(id=f"r{i}", name=f"R{i}", x=5.5 + 0.5 * i, y=5.5)
        c.intent = "rallying"
        w.creatures[c.id] = c
    sim._tick_predator(w, random.Random(0), 0.1)
    assert not p.active
    entry = w.predator_log[-1]
    assert entry["reason"] == "driven_off" and entry["rallied"] == 3
    assert entry["epoch"] == "abundance" and entry["duration_s"] >= 100.0


def test_a_visit_that_ends_in_kills_counts_its_bites():
    import random
    w = sim.World()
    w.sim_params["predator_max_kills"] = 1
    w.sim_params["predator_damage"] = 60.0
    w.sim_params["predator_cooldown"] = 0.0
    p = sim.Predator(x=5.0, y=5.0, active=True, visit_epoch="famine")
    w.predator = p
    prey = sim.Creature(id="c1", name="C1", x=5.5, y=5.0)
    w.creatures[prey.id] = prey
    for _ in range(3):
        if p.active:
            sim._tick_predator(w, random.Random(0), 0.1)
    entry = w.predator_log[-1]
    assert entry["reason"] == "kills" and entry["kills"] == 1 and entry["attacks"] == 2
    assert prey.vitality <= 0


def test_with_no_language_model_founders_get_curated_names():
    import asyncio
    import random
    name = asyncio.run(ge.generate_creature_name(None, {}, random.Random(0)))
    assert name in ge._CREATURE_NAMES


def test_no_llm_refuses_a_run_that_needs_the_model():
    from argparse import Namespace
    from examples.evolutionary_ecosystem.server import app
    ok = Namespace(no_llm=True, mutation_rate=0.0, recombination="locus")
    app._check_llm_free(ok)
    with pytest.raises(SystemExit):
        app._check_llm_free(Namespace(no_llm=True, mutation_rate=0.15, recombination="locus"))
    with pytest.raises(SystemExit):
        app._check_llm_free(Namespace(no_llm=True, mutation_rate=0.0, recombination="blend"))
    app._check_llm_free(Namespace(no_llm=False, mutation_rate=0.15, recombination="blend"))


def test_in_harsh_weather_the_climate_gene_decides():
    c = creature_with({
        "predator_defense": "Stands with the group against any predator [!rally].",
        "climate_survival": "Seeks shelter under trees when the weather turns [!approach(item=tree)].",
    })
    assay = brain.common_garden_assay(c)
    assert assay["storm"] == ["[!approach(item=tree)]"]
    assert assay["cold"] == ["[!approach(item=tree)]"]


def test_every_chunk_keeps_its_mutations_and_the_runs_metadata(tmp_path, monkeypatch):
    import asyncio
    import json
    from argparse import Namespace
    from examples.evolutionary_ecosystem.server import app
    from examples.evolutionary_ecosystem.server.epochs import EPOCHS
    monkeypatch.setattr(app, "args_ns", Namespace(output=str(tmp_path / "run.json"), chunk_size=10, seed=7))
    monkeypatch.setattr(app, "_chunk_index", 1)
    w = sim.World()
    w.epoch = EPOCHS[0]
    w.tick_count = 10
    ge.MUTATION_LOG.clear()
    ge.MUTATION_LOG.append({"locus": "foraging", "op": "mutated", "genome": "real"})
    asyncio.run(app._maybe_finalize_chunk(w))
    chunk = json.loads((tmp_path / "run_01.json").read_text())
    assert chunk["mutation_log"] == [{"locus": "foraging", "op": "mutated", "genome": "real"}]
    assert chunk["metadata"]["seed"] == 7 and chunk["metadata"]["chunk_index"] == 1
    assert ge.MUTATION_LOG == [] and app._chunk_index == 2


def test_the_simulation_sends_the_key_its_server_needs(monkeypatch):
    from argparse import Namespace
    from examples.evolutionary_ecosystem.server import app
    made = []
    monkeypatch.setattr(app, "LLM", lambda **kwargs: made.append(kwargs) or kwargs)
    monkeypatch.setattr(app, "_probe_openai_compat", lambda base_url, api_key=None: None)
    monkeypatch.setenv("GATEWAY_KEY_FOR_TEST", "k-123")
    key = app._server_key(Namespace(api_key_env="GATEWAY_KEY_FOR_TEST"))
    app._auto_llm(base_url="http://gateway/v1", model="m", api_key=key)
    app._auto_llm(base_url="http://local/v1", model="m")
    assert made[0]["api_key"] == "k-123" and "api_key" not in made[1]
    assert app._server_key(Namespace(api_key_env=None)) is None


def test_a_named_key_must_be_set_and_needs_a_server(monkeypatch):
    from argparse import Namespace
    from examples.evolutionary_ecosystem.server import app
    monkeypatch.delenv("GATEWAY_KEY_FOR_TEST", raising=False)
    app._check_api_key(Namespace(api_key_env=None, base_url=None))
    with pytest.raises(SystemExit):
        app._check_api_key(Namespace(api_key_env="GATEWAY_KEY_FOR_TEST", base_url="http://gateway/v1"))
    monkeypatch.setenv("GATEWAY_KEY_FOR_TEST", "k-123")
    with pytest.raises(SystemExit):
        app._check_api_key(Namespace(api_key_env="GATEWAY_KEY_FOR_TEST", base_url=None))
    app._check_api_key(Namespace(api_key_env="GATEWAY_KEY_FOR_TEST", base_url="http://gateway/v1"))


def test_a_model_needs_a_server_to_go_to():
    from argparse import Namespace
    from examples.evolutionary_ecosystem.server import app
    check = app._check_model_server
    check(Namespace(model=None, base_url=None, no_llm=False))
    check(Namespace(model="gemma4:e2b", base_url="http://localhost:11434/v1", no_llm=False))
    check(Namespace(model="claude-opus-5-5", base_url=None, no_llm=False))
    check(Namespace(model="gemma3:4b-cloud", base_url=None, no_llm=False))
    check(Namespace(model="gemma4:e2b", base_url=None, no_llm=True))
    with pytest.raises(SystemExit):
        check(Namespace(model="gemma4:e2b", base_url=None, no_llm=False))


# --- births still to come (section 12) -----------------------------------------------


def _nearly_full_world():
    import asyncio
    w = sim.World(creatures={f"c{i}": object() for i in range(49)},
                  breed_queue=asyncio.Queue(), birth_queue=asyncio.Queue(),
                  breeding_queue=sim.BreedingQueue())
    w.sim_params["max_population"] = 50
    return w


def test_a_birth_still_to_come_counts_against_the_ceiling():
    assert sim.density_factor(_nearly_full_world()) > 0.0
    for place in ("breed_queue", "breeding_queue", "birth_queue"):
        w = _nearly_full_world()
        getattr(w, place).put_nowait("a conception")
        assert sim.births_pending(w) == 1
        assert sim.density_factor(w) == 0.0, place


def test_a_breeding_ends_pending_whether_it_fails_or_not(monkeypatch):
    """A failed breeding leaves the count. A finished one moves to the birth queue."""
    import asyncio
    from types import SimpleNamespace

    async def scenario(fail):
        async def breed(request, *args):
            if fail:
                raise RuntimeError("the model is down")
            return SimpleNamespace(child_name="Kit", parent_a_name="A", parent_b_name="B")

        monkeypatch.setattr(ge, "breed_offspring", breed)
        w = _nearly_full_world()
        worker = asyncio.create_task(
            ge.breeding_worker(None, None, w.breeding_queue, w.birth_queue, None))
        await w.breeding_queue.put(SimpleNamespace(child_name="Kit"))
        assert sim.births_pending(w) == 1
        await w.breeding_queue.join()
        worker.cancel()
        return w

    failed = asyncio.run(scenario(fail=True))
    assert failed.breeding_queue.open == 0 and sim.births_pending(failed) == 0
    bred = asyncio.run(scenario(fail=False))
    assert bred.breeding_queue.open == 0 and sim.births_pending(bred) == 1


# --- diploid founders (section 14) ---------------------------------------------------


def _founder_genes(seed):
    import asyncio
    import random
    return asyncio.run(ge.generate_npc_genes(None, random.Random(seed)))


def test_a_haploid_founder_is_built_from_the_same_draws_as_before():
    import random
    genes = _founder_genes(1)
    old_rng, new_rng = random.Random(7), random.Random(7)
    old = ge.build_corpus("X", genes, dominances=ge.random_founder_dominances(old_rng))
    corpus, expressed = ge.founder_genome("X", genes, new_rng, ploidy="haploid")
    assert ge.genotype_record(corpus) == ge.genotype_record(old)
    assert expressed == genes
    assert old_rng.random() == new_rng.random()


def test_a_diploid_founder_carries_two_alleles_and_expresses_the_dominant():
    import random
    genes_a, genes_b = _founder_genes(1), _founder_genes(2)
    corpus, expressed = ge.founder_genome("X", genes_a, random.Random(7),
                                          ploidy="diploid_dominant", genes_b=genes_b)
    record = ge.genotype_record(corpus)
    assert set(record) == {c for c in ge.BEHAVIOR_CATEGORIES if genes_a.get(c)}
    differ = 0
    for locus, alleles in record.items():
        assert sorted(a["allele"] for a in alleles) == ["a", "b"] or genes_a[locus] == genes_b[locus]
        by = {a["allele"]: a for a in alleles}
        if "b" in by:
            assert by["a"]["text"] == genes_a[locus] and by["b"]["text"] == genes_b[locus]
            winner = max(by.values(), key=lambda a: a["dominance"])
            assert expressed[locus] == winner["text"]
            differ += genes_a[locus] != genes_b[locus]
    assert differ > 0          # the two alleles are drawn independently


def test_a_diploid_founder_passes_either_allele():
    import asyncio
    import random
    ga, gb, gc, gd = (_founder_genes(s) for s in (1, 2, 3, 4))
    mother, mg = ge.founder_genome("M", ga, random.Random(1), ploidy="diploid_dominant", genes_b=gb)
    father, fg = ge.founder_genome("F", gc, random.Random(2), ploidy="diploid_dominant", genes_b=gd)
    locus = next(c for c in ge.BEHAVIOR_CATEGORIES if ga.get(c) and ga[c] != gb[c])
    seen = set()
    for seed in range(40):
        child, _ = asyncio.run(ge.inherit_genome(
            (mother, father), (mg, fg), ("M", "F"), f"K{seed}",
            recombination="locus", ploidy="diploid_dominant", mutation_rate=0.0,
            llm=None, rng=random.Random(seed)))
        texts = {a["text"] for a in ge.genotype_record(child)[locus]}
        seen |= texts & {ga[locus], gb[locus]}
    assert seen == {ga[locus], gb[locus]}


def test_the_runner_gives_only_diploid_founders_a_second_allele(monkeypatch):
    import asyncio
    import random
    from types import SimpleNamespace
    from examples.evolutionary_ecosystem.server import app

    def second_alleles(ploidy):
        got = []
        monkeypatch.setattr(app, "rng", random.Random(1))
        monkeypatch.setattr(app, "founder_rng", random.Random("founders-1"))
        monkeypatch.setattr(app, "shadow_rng", random.Random("shadow-1"))
        monkeypatch.setattr(app, "world", sim.World(ploidy=ploidy))
        monkeypatch.setattr(app, "brain_engine", SimpleNamespace(agents={}))
        monkeypatch.setattr(app, "_make_retriever", lambda corpus: None)
        monkeypatch.setattr(app, "CreatureAgent", lambda *args: None)

        async def name(llm, genes, rng=None):
            return "Pip"

        async def make(cid, genes, name, embedder, bear_config, rng, **kwargs):
            got.append(kwargs.get("genes_b"))
            return SimpleNamespace(name=name, corpus=None, shadow_corpus=None, shadow_genes=None,
                                   appearance=SimpleNamespace(body_radius=1.0, primary_hue=0.0),
                                   skills=SimpleNamespace(speed_base=1.0))

        monkeypatch.setattr(app, "generate_creature_name", name)
        monkeypatch.setattr(app, "_make_creature", make)
        assert asyncio.run(app._add_one_creature())
        shadow, _ = asyncio.run(app._shadow_founder("Pip"))
        return got[0], {len(v) for v in ge.genotype_record(shadow).values()}

    genes_b, shadow_counts = second_alleles("haploid")
    assert genes_b is None and shadow_counts == {1}
    genes_b, shadow_counts = second_alleles("diploid_dominant")
    assert genes_b and 2 in shadow_counts
