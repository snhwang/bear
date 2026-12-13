#!/usr/bin/env python3
"""Controlled crosses, Mendel-style, for H4a and H4b.

Two parents differ at one locus, predator defense. One carries an allele whose
markers say flee, the other one whose markers say rally. Every other locus
carries the same founder allele in both. P1 x P2 gives heterozygous F1s, and
F1 x F1 gives the F2. Every creature is scored with the common-garden assay: in
each situation, which instruction would decide, and so which allele.

Two crosses:

- ``dominant`` (H4a). The two alleles have distinct dominance scores, so a
  heterozygote expresses one of them. Expected F2: 1:2:1 by genotype, and 3:1 by
  phenotype in the predator situations. Tests: chi-square against each.
- ``tied`` (H4b). Equal scores, so a heterozygote expresses both and retrieval
  chooses between them by situation. Reported: which allele decides each
  situation, in heterozygotes.

Heterozygotes that share an allele pair are identical at the locus, so their
assays agree, and the F2 replicates the cross, not the allele pair. H4b is
therefore replicated across allele pairs as well (``pairs``): every flee allele
in the founder pool against every rally allele, as tied heterozygotes in both
allele orders.

Inheritance runs through ``gene_engine.inherit_genome``, the code the simulator
breeds with, with mutation off, so no language model is needed. Retrieval decides
the phenotype, so use the embedding model the runs use (bge-base, the default).
Set BEAR_FOUNDER_ALLELES to cross the reviewed founder alleles.

Run from the repo root:
    python examples/evolutionary_ecosystem/analysis/crosses.py --n-f2 200 --out crosses.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import random
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(".")))

from bear import Config, EmbeddingBackend, Retriever  # noqa: E402
from bear.markers import parse_actions  # noqa: E402
from bear.retriever import Embedder  # noqa: E402
from examples.evolutionary_ecosystem.server import brain, gene_engine as ge, sim  # noqa: E402

LOCUS = "predator_defense"
FLEE, RALLY = "[!flee]", "[!rally]"
PREDATOR_SITUATIONS = ("predator_near", "predator_far")
SCORES = {"dominant": (0.8, 0.3), "tied": (0.5, 0.5)}
PLOIDY = {"dominant": "diploid_dominant", "tied": "diploid_codominant"}


@dataclass
class Line:
    """One creature in a cross: its name, genotype (corpus) and expressed genes."""
    name: str
    corpus: object
    genes: dict[str, str]


def signatures(text: str) -> set[str]:
    return {text[s:e] for s, e in (m.span for m in parse_actions(text))}


def test_alleles() -> tuple[list[str], list[str]]:
    """The founder alleles at predator defense whose markers say flee and not rally,
    and those that say rally and not flee, as founders would carry them."""
    flee, rally = [], []
    for entry in ge.founder_allele_pool():
        if entry["category"] != LOCUS:
            continue
        text = ge._founder(entry["text"], LOCUS)
        sig = signatures(text)
        if FLEE in sig and RALLY not in sig and text not in flee:
            flee.append(text)
        elif RALLY in sig and FLEE not in sig and text not in rally:
            rally.append(text)
    return flee, rally


def parent(name: str, background: dict[str, str], allele: str, score: float) -> Line:
    """A founder that carries ``allele`` at predator defense and ``background``
    everywhere else. Founders are built haploid, so in a diploid cross each one
    passes the same allele to every child, as a homozygote does."""
    genes = {**background, LOCUS: allele}
    scores = {cat: 1.0 for cat in ge.GENE_CATEGORIES}
    scores[LOCUS] = score
    return Line(name, ge.build_corpus(name, genes, dominances=scores), genes)


async def offspring(a: Line, b: Line, name: str, ploidy: str, rng: random.Random) -> Line:
    corpus, genes = await ge.inherit_genome(
        (a.corpus, b.corpus), (a.genes, b.genes), (a.name, b.name), name,
        recombination="locus", ploidy=ploidy, mutation_rate=0.0, llm=None, rng=rng,
    )
    return Line(name, corpus, genes)


class Assayer:
    """Scores creatures with the common-garden assay, the way the simulator would
    see them: expressed corpus, shared embedder, cached instruction vectors."""

    def __init__(self, embedding_model: str, cache_dir: str):
        self.config = Config(embedding_backend=EmbeddingBackend.NUMPY,
                             embedding_model=embedding_model, mandatory_tags=[],
                             **ge.retrieval_settings())
        self.embedder = Embedder(embedding_model)
        self.cache_dir = cache_dir

    def __call__(self, line: Line, ploidy: str) -> dict[str, object]:
        retriever = Retriever(ge.expressed_corpus(line.corpus, ploidy), config=self.config)
        retriever._embedder = self.embedder
        retriever.build_index(cache_dir=self.cache_dir)
        creature = sim.Creature(
            id=line.name, name=line.name, x=0.0, y=0.0, genes=line.genes,
            skills=ge.extract_skills(line.genes, self.embedder),
            corpus=line.corpus, retriever=retriever,
        )
        # As the simulator does after building a creature. Under fixed
        # physiology it replaces the gait gene's skills with a plain set, so no
        # skill tag enters the situation. Without it a fixed-physiology rebuild
        # disagreed with the run it rebuilt.
        sim.apply_physiology(creature)
        return brain.assay_decisions(creature)


def decided_by(inst, flee: str, rally: str) -> str:
    """``flee`` or ``rally`` when a predator-defense allele decided, else the locus
    that did, or ``none``."""
    if inst is None:
        return "none"
    locus = (inst.metadata or {}).get("gene_category")
    if locus != LOCUS:
        return f"locus:{locus}"
    return "flee" if inst.content == flee else "rally" if inst.content == rally else "other_allele"


def record(line: Line, generation: str, decisions: dict, flee: str, rally: str) -> dict:
    texts = [a["text"] for a in ge.genotype_record(line.corpus).get(LOCUS, [])]
    dose = sum(t == flee for t in texts)
    return {
        "name": line.name,
        "generation": generation,
        "genotype": {2: "FF", 1: "FR", 0: "RR"}.get(dose, "?") if len(texts) == 2 else "?",
        "locus_alleles": [ge.allele_id(t) for t in texts],
        "decided": {s: decided_by(inst, flee, rally) for s, inst in decisions.items()},
        "markers": {s: brain.behavioral_markers(inst) for s, inst in decisions.items()},
    }


# --- statistics --------------------------------------------------------------------


def chi_square(observed: list[int], ratio: list[float]) -> dict:
    """Pearson chi-square of ``observed`` against ``ratio``. Exact p for 1 and 2
    degrees of freedom, the only ones used here."""
    n = sum(observed)
    if n == 0:
        return {"n": 0, "chi2": None, "df": len(ratio) - 1, "p": None}
    total = sum(ratio)
    expected = [n * r / total for r in ratio]
    chi2 = sum((o - e) ** 2 / e for o, e in zip(observed, expected))
    df = len(ratio) - 1
    p = math.erfc(math.sqrt(chi2 / 2)) if df == 1 else math.exp(-chi2 / 2)
    return {"n": n, "observed": observed, "expected": [round(e, 2) for e in expected],
            "chi2": round(chi2, 4), "df": df, "p": p}


def wilson(k: int, n: int, z: float = 1.959964) -> list[float] | None:
    """95% Wilson interval for a proportion k/n."""
    if n == 0:
        return None
    p = k / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return [round(centre - half, 4), round(centre + half, 4)]


def summarize(cross: str, f2: list[dict]) -> dict:
    genotypes = Counter(r["genotype"] for r in f2)
    out = {
        "genotypes": dict(genotypes),
        "genotype_1_2_1": chi_square([genotypes["FF"], genotypes["FR"], genotypes["RR"]], [1, 2, 1]),
        "phenotypes": {},
        "heterozygotes": {},
    }
    dominant = "flee" if SCORES[cross][0] > SCORES[cross][1] else "rally"
    for situation in brain.ASSAY_SITUATIONS:
        counts = Counter(r["decided"][situation] for r in f2)
        entry = {"counts": dict(counts)}
        if cross == "dominant" and situation in PREDATOR_SITUATIONS:
            recessive = "rally" if dominant == "flee" else "flee"
            # Only creatures the locus decided for can show its phenotype.
            entry["dominant_3_1"] = chi_square([counts[dominant], counts[recessive]], [3, 1])
            entry["decided_elsewhere"] = sum(v for k, v in counts.items() if k not in ("flee", "rally"))
        out["phenotypes"][situation] = entry
        het = Counter(r["decided"][situation] for r in f2 if r["genotype"] == "FR")
        out["heterozygotes"][situation] = dict(het)
    return out


# --- the crosses -------------------------------------------------------------------


async def run_cross(cross: str, background: dict, flee: str, rally: str, n_f2: int,
                    assay: Assayer, rng: random.Random) -> dict:
    ploidy = PLOIDY[cross]
    s_flee, s_rally = SCORES[cross]
    p1 = parent("P1", background, flee, s_flee)
    p2 = parent("P2", background, rally, s_rally)
    f1 = [await offspring(p1, p2, f"F1-{i}", ploidy, rng) for i in range(2)]
    f2 = [await offspring(f1[0], f1[1], f"F2-{i}", ploidy, rng) for i in range(n_f2)]
    rows = {
        "parents": [record(p, "P", assay(p, ploidy), flee, rally) for p in (p1, p2)],
        "f1": [record(c, "F1", assay(c, ploidy), flee, rally) for c in f1],
        "f2": [record(c, "F2", assay(c, ploidy), flee, rally) for c in f2],
    }
    return {"ploidy": ploidy, "dominance": {"flee": s_flee, "rally": s_rally},
            **rows, "summary": summarize(cross, rows["f2"])}


async def run_pairs(background: dict, flees: list[str], rallies: list[str], assay: Assayer,
                    rng: random.Random, max_pairs: int | None) -> dict:
    """H4b across allele pairs: each tied heterozygote, in both allele orders."""
    ploidy = PLOIDY["tied"]
    pairs = [(f, r) for f in flees for r in rallies][:max_pairs]
    rows = []
    for i, (flee, rally) in enumerate(pairs):
        pf = parent(f"F{i}", background, flee, 0.5)
        pr = parent(f"R{i}", background, rally, 0.5)
        for order, (a, b) in (("flee_first", (pf, pr)), ("rally_first", (pr, pf))):
            het = await offspring(a, b, f"H{i}-{order}", ploidy, rng)
            rec = record(het, "F1", assay(het, ploidy), flee, rally)
            rows.append({"pair": i, "order": order, "flee": ge.allele_id(flee),
                         "rally": ge.allele_id(rally), **rec})
    # A pair is situational when its deciding allele differs between situations
    # the locus decides, in both allele orders.
    situational = 0
    for i in range(len(pairs)):
        orders = [r for r in rows if r["pair"] == i]
        alleles = [{v for v in r["decided"].values() if v in ("flee", "rally")} for r in orders]
        if all(len(a) == 2 for a in alleles):
            situational += 1
    return {"n_pairs": len(pairs), "situational": situational,
            "situational_ci95": wilson(situational, len(pairs)), "rows": rows}


async def main_async(args) -> dict:
    ge.configure_founders_from_env()
    # As the simulator's options. A caller whose args lack one, as the ALife H4
    # rerun script's do, keeps what it configured itself.
    if getattr(args, "template_defaults", None) is not None:
        brain.configure_template_defaults(args.template_defaults == "on")
    if getattr(args, "names_in_match", None) is not None:
        ge.configure_names_in_match(args.names_in_match == "on")
    if getattr(args, "retrieval", None) is not None:
        ge.configure_retrieval(args.retrieval)
    if getattr(args, "predator_situation", None) is not None:
        ge.configure_predator_situation(args.predator_situation)
    rng = random.Random(args.seed)
    background = await ge.generate_npc_genes(None, random.Random(args.background_seed))
    flees, rallies = test_alleles()
    if not flees or not rallies:
        raise SystemExit("the founder pool has no flee-only or no rally-only allele at predator defense")
    flee, rally = flees[0], rallies[0]
    with tempfile.TemporaryDirectory() as cache_dir:
        assay = Assayer(args.embedding_model, cache_dir)
        if args.physiology == "fixed":
            sim.configure_physiology(ge.founder_physiology(
                assay.embedder, assay.config, list(sim.PHYSIOLOGY_PROBES.values())))
        else:
            sim.configure_physiology(None)
        crosses = {cross: await run_cross(cross, background, flee, rally, args.n_f2, assay, rng)
                   for cross in ("dominant", "tied")}
        pairs = await run_pairs(background, flees, rallies, assay, rng, args.max_pairs)
    return {
        "metadata": {
            "seed": args.seed, "background_seed": args.background_seed, "n_f2": args.n_f2,
            "embedding_model": args.embedding_model, "locus": LOCUS,
            "alleles": {"flee": {"id": ge.allele_id(flee), "text": flee},
                        "rally": {"id": ge.allele_id(rally), "text": rally}},
            "background": background,
            "founder_alleles": ge.founder_alleles_source(),
            "marker_table": ge.marker_table_fingerprint(),
            "physiology": args.physiology,
            "physiology_values": (None if sim.FIXED_PHYSIOLOGY is None
                                  else sim.FIXED_PHYSIOLOGY.to_dict()),
            "template_defaults": "on" if brain.TEMPLATE_DEFAULTS else "off",
            "names_in_match": "on" if ge.NAMES_IN_MATCH else "off",
            "retrieval": ge.RETRIEVAL,
            "predator_situation": ge.PREDATOR_SITUATION,
        },
        "crosses": crosses,
        "pairs": pairs,
    }


def report(result: dict) -> None:
    for cross, data in result["crosses"].items():
        s = data["summary"]
        g = s["genotype_1_2_1"]
        print(f"{cross}: F2 genotypes {s['genotypes']}  1:2:1 chi2={g['chi2']} p={g['p']:.3g}")
        for situation in PREDATOR_SITUATIONS:
            entry = s["phenotypes"][situation]
            line = f"  {situation}: {entry['counts']}"
            if "dominant_3_1" in entry and entry["dominant_3_1"]["n"]:
                t = entry["dominant_3_1"]
                line += f"  3:1 chi2={t['chi2']} p={t['p']:.3g}"
            print(line)
        if cross == "tied":
            for situation, counts in s["heterozygotes"].items():
                print(f"  heterozygotes, {situation}: {counts}")
    p = result["pairs"]
    print(f"pairs: {p['situational']}/{p['n_pairs']} situational, 95% CI {p['situational_ci95']}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--n-f2", type=int, default=200, dest="n_f2")
    ap.add_argument("--seed", type=int, default=20261003)
    ap.add_argument("--background-seed", type=int, default=0, dest="background_seed",
                    help="Seed for the founder genome every parent shares at the other loci.")
    ap.add_argument("--max-pairs", type=int, default=None, dest="max_pairs",
                    help="Cap the allele pairs crossed for H4b. Default: all.")
    ap.add_argument("--embedding-model", default="BAAI/bge-base-en-v1.5", dest="embedding_model")
    ap.add_argument("--physiology", choices=["genetic", "fixed"], default="genetic",
                    help="As the simulator's --physiology. Set it to what the runs being "
                         "compared used. Fixed gives every creature the founder mean and "
                         "a plain skill set.")
    ap.add_argument("--template-defaults", choices=["on", "off"], default="on",
                    dest="template_defaults", help="As the simulator's --template-defaults.")
    ap.add_argument("--names-in-match", choices=["off", "on"], default="off",
                    dest="names_in_match", help="As the simulator's --names-in-match.")
    ap.add_argument("--retrieval", choices=["current", "0.3"], default="current",
                    help="As the simulator's --retrieval.")
    ap.add_argument("--predator-situation", choices=["current", "0.6.1"], default="current",
                    dest="predator_situation", help="As the simulator's --predator-situation.")
    ap.add_argument("--out", default="crosses.json")
    args = ap.parse_args()
    result = asyncio.run(main_async(args))
    Path(args.out).write_text(json.dumps(result, indent=2), encoding="utf-8")
    report(result)
    print(f"Saved {args.out}")


if __name__ == "__main__":
    main()
