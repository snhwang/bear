"""Smoke + golden tests for the genetics API and core Corpus serde.

Runnable directly (``python test_genetics_api.py``) or via pytest.
"""

from __future__ import annotations

import sys
from pathlib import Path

# Make the server package importable when run as a script.
_SERVER = Path(__file__).resolve().parents[1] / "server"
if str(_SERVER) not in sys.path:
    sys.path.insert(0, str(_SERVER))

from bear.corpus import Corpus  # noqa: E402

import genetics_api as gx  # noqa: E402

PARENT_A = {
    "personality": "bold and curious, charges toward anything new",
    "foraging": "methodically sniffs out buried roots and cracks open hard shells",
    "predator_defense": "freezes and blends into shadow when threatened",
    "movement_style": "sprints in tight circles to confuse pursuers",
}
PARENT_B = {
    "personality": "shy and cautious, hangs back and observes",
    "foraging": "grazes lazily on surface berries within easy reach",
    "predator_defense": "bolts at the first sign of danger",
    "movement_style": "bounces in long lazy arcs",
}


def test_core_corpus_serde_roundtrip() -> None:
    corpus = gx.genes_to_corpus("p", PARENT_A, dominances={"personality": 0.8})
    restored = Corpus.from_dicts(corpus.to_dicts())
    assert len(restored) == len(corpus)
    a = {i.id: i for i in corpus}
    b = {i.id: i for i in restored}
    assert a.keys() == b.keys()
    for k in a:
        assert a[k].content == b[k].content
        assert a[k].metadata == b[k].metadata
        assert a[k].type == b[k].type
    # JSON string path too
    assert len(Corpus.from_json(corpus.to_json())) == len(corpus)
    print("[ok] core Corpus serde round-trips")


def _breed(recomb: str, ploidy: str, seed: int) -> gx.BreedResponse:
    req = gx.BreedRequest(
        child_name="child-1",
        seed=seed,
        model=gx.BreedingModel(recombination=recomb, ploidy=ploidy),
        parent_a=gx.Parent(name="alfa", genes=PARENT_A),
        parent_b=gx.Parent(name="bravo", genes=PARENT_B),
    )
    return gx.breed_endpoint(req)


def test_all_breeding_models_run() -> None:
    for recomb in ("locus", "splice"):
        for ploidy in ("haploid", "diploid_dominant", "diploid_codominant"):
            resp = _breed(recomb, ploidy, seed=42)
            assert resp.genes, f"{recomb}/{ploidy} produced no expressed genes"
            # movement_style must survive (the example's build_corpus drops it;
            # our genotype corpus keeps it).
            if recomb == "locus":
                assert "movement_style" in resp.genes, "movement_style not bred"
            # child genotype must round-trip through express()
            reexpressed = gx.express_endpoint(
                gx.ExpressRequest(corpus=resp.corpus, ploidy=ploidy)
            ).genes
            assert reexpressed, "express() on child corpus returned nothing"
            print(f"[ok] {recomb}/{ploidy}: {len(resp.genes)} loci, "
                  f"{len(resp.genotype)} diploid pairs")


def test_determinism_and_seed_sensitivity() -> None:
    # Same seed -> identical result (reproducible lineages).
    a = _breed("locus", "diploid_dominant", seed=7)
    b = _breed("locus", "diploid_dominant", seed=7)
    assert a.genes == b.genes, "same seed must give same genes"

    # Seed sensitivity is visible in haploid coin-flip mode, where each locus
    # segregates one parent per seed. (Diploid F1 from single-allele founders is
    # seed-independent: each parent contributes its lone allele regardless.)
    variants = {tuple(sorted(_breed("locus", "haploid", seed=s).genes.items()))
                for s in range(20)}
    assert len(variants) > 1, "haploid breeding should vary across seeds"
    print(f"[ok] determinism: same seed reproduces; haploid yields "
          f"{len(variants)} distinct phenotypes over 20 seeds")


if __name__ == "__main__":
    test_core_corpus_serde_roundtrip()
    test_all_breeding_models_run()
    test_determinism_and_seed_sensitivity()
    print("\nALL GENETICS API SMOKE TESTS PASSED")
