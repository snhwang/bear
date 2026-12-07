"""The neutral shadow genome (H3) and the controlled-cross harness (H4a, H4b)."""

from __future__ import annotations

import asyncio
import random
from argparse import Namespace
from collections import Counter

import pytest

from bear import Config, Retriever
from bear.retriever import Embedder
from examples.evolutionary_ecosystem.analysis import crosses
from examples.evolutionary_ecosystem.server import gene_engine as ge, sim


class StubLLM:
    def __init__(self, reply):
        self.reply = reply

    async def generate(self, **kwargs):
        from types import SimpleNamespace
        return SimpleNamespace(content=self.reply)


def genes(label):
    return {c: f"{label} allele for {c}." for c in ge.GENE_CATEGORIES}


def request(mutation_rate=0.0, ploidy="haploid", shadow=True):
    a, b = genes("Real A"), genes("Real B")
    extra = {}
    if shadow:
        sa, sb = genes("Shadow A"), genes("Shadow B")
        extra = dict(shadow_a_corpus=ge.build_corpus("Ada", sa), shadow_b_corpus=ge.build_corpus("Bo", sb),
                     shadow_a_genes=sa, shadow_b_genes=sb)
    return ge.BreedRequest(
        parent_a_genes=a, parent_b_genes=b, parent_a_name="Ada", parent_b_name="Bo",
        parent_a_corpus=ge.build_corpus("Ada", a), parent_b_corpus=ge.build_corpus("Bo", b),
        parent_a_appear=ge.AppearanceParams(), parent_b_appear=ge.AppearanceParams(),
        parent_a_fitness=50.0, parent_b_fitness=50.0, child_name="AdaBo", child_id="c9",
        spawn_x=1.0, spawn_y=1.0, generation=1, mutation_rate=mutation_rate, ploidy=ploidy, **extra,
    )


def breed(req):
    return asyncio.run(ge.breed_offspring(
        req, StubLLM("A freshly worded gene."), Embedder(model_name="hash"), random.Random(3),
        Config(embedding_model="hash"), shadow_rng=random.Random(7),
    ))


def texts(corpus):
    return [a["text"] for alleles in ge.genotype_record(corpus).values() for a in alleles]


# --- the neutral shadow ---------------------------------------------------------------


@pytest.mark.parametrize("ploidy", ["haploid", "diploid_codominant"])
def test_the_shadow_is_inherited_from_the_parents_shadows(ploidy):
    result = breed(request(ploidy=ploidy))
    assert texts(result.corpus) and all(t.startswith("Real") for t in texts(result.corpus))
    assert texts(result.shadow_corpus) and all(t.startswith("Shadow") for t in texts(result.shadow_corpus))
    for alleles in ge.genotype_record(result.shadow_corpus).values():
        assert all(a["origin"]["parent"] in ("Ada", "Bo") for a in alleles)
    assert set(result.shadow_genes) == set(ge.GENE_CATEGORIES)


def test_the_shadow_does_not_shift_the_real_genomes_draws():
    with_shadow = breed(request(mutation_rate=0.5))
    without = breed(request(mutation_rate=0.5, shadow=False))
    assert ge.genotype_record(with_shadow.corpus) == ge.genotype_record(without.corpus)
    assert without.shadow_corpus is None


def test_shadow_mutations_are_logged_against_the_shadow():
    ge.MUTATION_LOG.clear()
    breed(request(mutation_rate=1.0))
    by_genome = Counter(entry["genome"] for entry in ge.MUTATION_LOG)
    assert by_genome["real"] > 0 and by_genome["shadow"] == by_genome["real"]
    ge.MUTATION_LOG.clear()
    breed(request(mutation_rate=1.0, shadow=False))
    assert {entry["genome"] for entry in ge.MUTATION_LOG} == {"real"}


def test_the_shadow_is_logged_but_never_expressed():
    corpus = ge.build_corpus("C1", {"predator_defense": ge.with_founder_condition(
        "predator_defense", "Runs uphill from any predator [!flee].")})
    retriever = Retriever(corpus, config=Config(embedding_model="hash"))
    retriever.build_index()
    shadow_gene = ge.with_founder_condition("predator_defense", "Stands with the group [!rally].")
    shadow = ge.build_corpus("C1", {"predator_defense": shadow_gene})
    c = sim.Creature(id="c1", name="C1", x=3.0, y=5.0, corpus=corpus, retriever=retriever,
                     shadow_corpus=shadow)
    w = sim.World()
    w.creatures[c.id] = c
    record = sim.creature_record(w, c, None)
    assert record["assay"]["predator_near"] == ["[!flee]"]
    assert [a["text"] for a in record["shadow_genotype"]["predator_defense"]] == [shadow_gene]
    c.shadow_corpus = None
    assert "shadow_genotype" not in sim.creature_record(w, c, None)


def test_the_shadow_needs_the_live_runner():
    from examples.evolutionary_ecosystem.server import app
    app._check_shadow(Namespace(shadow="on", headless=False))
    app._check_shadow(Namespace(shadow="off", headless=True))
    with pytest.raises(SystemExit):
        app._check_shadow(Namespace(shadow="on", headless=True))


# --- the cross harness -----------------------------------------------------------------


FLEE = ge.with_founder_condition("predator_defense", "Bolts for the trees at the first sign of a predator [!flee].")
RALLY = ge.with_founder_condition("predator_defense", "Calls the others and stands its ground against a predator [!rally].")


def f1_pair(cross):
    background = genes("Shared")
    s_flee, s_rally = crosses.SCORES[cross]
    p1 = crosses.parent("P1", background, FLEE, s_flee)
    p2 = crosses.parent("P2", background, RALLY, s_rally)
    ploidy = crosses.PLOIDY[cross]
    rng = random.Random(1)
    return [asyncio.run(crosses.offspring(p1, p2, f"F1-{i}", ploidy, rng)) for i in range(2)]


def test_an_f2_segregates_one_two_one():
    f1 = f1_pair("dominant")
    rng = random.Random(5)
    doses = Counter()
    for i in range(400):
        child = asyncio.run(crosses.offspring(f1[0], f1[1], f"F2-{i}", "diploid_dominant", rng))
        locus = [t for t in texts(child.corpus) if t in (FLEE, RALLY)]
        assert len(locus) == 2
        doses[locus.count(FLEE)] += 1
    test = crosses.chi_square([doses[2], doses[1], doses[0]], [1, 2, 1])
    assert test["n"] == 400 and test["p"] > 0.001


def at_locus(corpus, ploidy):
    return {i.content for i in ge.expressed_corpus(corpus, ploidy)
            if (i.metadata or {}).get("gene_category") == crosses.LOCUS}


def test_dominance_scores_decide_what_a_heterozygote_expresses():
    assert at_locus(f1_pair("dominant")[0].corpus, "diploid_dominant") == {FLEE}
    assert at_locus(f1_pair("tied")[0].corpus, "diploid_codominant") == {FLEE, RALLY}


def test_a_recessive_allele_never_decides_in_a_heterozygote():
    assay = crosses.Assayer("hash", cache_dir=None)
    het = f1_pair("dominant")[0]
    rec = crosses.record(het, "F1", assay(het, "diploid_dominant"), FLEE, RALLY)
    assert rec["genotype"] == "FR"
    assert "rally" not in rec["decided"].values()


def test_chi_square_and_wilson_match_known_values():
    assert crosses.chi_square([30, 10], [3, 1])["chi2"] == 0
    assert crosses.chi_square([60, 40], [1, 1])["p"] == pytest.approx(0.0455, abs=1e-4)
    assert crosses.chi_square([10, 20, 70], [1, 2, 1])["p"] < 1e-6
    assert crosses.chi_square([], [3, 1])["p"] is None
    low, high = crosses.wilson(5, 10)
    assert low == pytest.approx(1 - high, abs=1e-3) and low < 0.5 < high
    assert crosses.wilson(0, 0) is None


@pytest.mark.parametrize("physiology", ["genetic", "fixed"])
def test_the_harness_runs_end_to_end(physiology):
    args = Namespace(seed=1, background_seed=0, n_f2=8, max_pairs=2, embedding_model="hash",
                     physiology=physiology)
    try:
        result = asyncio.run(crosses.main_async(args))
    finally:
        sim.configure_physiology(None)
    assert result["metadata"]["physiology"] == physiology
    assert (result["metadata"]["physiology_values"] is None) == (physiology == "genetic")
    assert set(result["crosses"]) == {"dominant", "tied"}
    for data in result["crosses"].values():
        assert len(data["f2"]) == 8 and sum(data["summary"]["genotypes"].values()) == 8
        assert all(r["genotype"] == "FR" for r in data["f1"])
    assert result["pairs"]["n_pairs"] == 2 and len(result["pairs"]["rows"]) == 4
