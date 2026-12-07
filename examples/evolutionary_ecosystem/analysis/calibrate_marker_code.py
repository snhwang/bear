#!/usr/bin/env python3
"""Calibrate interpret mode on the gene bank's hand-placed markers.

Some gene bank genes carry markers their authors placed by hand. This script
strips those markers, lets an interpreter express markers from the prose alone,
and compares. The embedding and entailment interpreters are swept over their
cutoff (radius or probability) and over how many markers a clause may carry,
with precision, recall and F1 for each setting. The best setting is then broken
down by marker, and every gene where meaning and marker disagree is listed,
which is where negation failures show up. The model interpreter is scored once.

Genes the authors left unmarked are scored separately. Their markers come from
the category templates instead, so an inserted marker there is a false positive
only in a loose sense.

Run from the repo root:
    python examples/evolutionary_ecosystem/analysis/calibrate_marker_code.py
    python examples/evolutionary_ecosystem/analysis/calibrate_marker_code.py --interpreter entailment
    python examples/evolutionary_ecosystem/analysis/calibrate_marker_code.py \\
        --interpreter llm --model qwen3.8:27b --base-url http://localhost:11434
    python examples/evolutionary_ecosystem/analysis/calibrate_marker_code.py \\
        --interpreter llm --backend openai --model Qwen3.8-27B --base-url http://localhost:8355/v1

The model is called with thinking off and no reasoning fallback, so a reasoning
model answers directly instead of spending its budget on, or returning, its
reasoning.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(".")))

from bear.marker_code import (  # noqa: E402
    EmbeddingInterpreter,
    EntailmentInterpreter,
    LLMInterpreter,
    cross_encoder_nli,
)
from bear.markers import parse_actions, strip_actions  # noqa: E402
from examples.evolutionary_ecosystem.eval.harness import GENE_BANK, get_embedder  # noqa: E402
from examples.evolutionary_ecosystem.server.gene_engine import ECOSYSTEM_MARKER_CODE  # noqa: E402

CODE = ECOSYSTEM_MARKER_CODE
SIGNATURES = set(CODE.signatures)
DEFAULT_NLI = "cross-encoder/nli-deberta-v3-xsmall"


def labelled_genes():
    """(archetype, category, prose, true markers) for every gene bank gene."""
    for index, archetype in enumerate(GENE_BANK):
        for category, text in archetype.items():
            truth = {text[s:e] for s, e in (m.span for m in parse_actions(text))} & SIGNATURES
            yield index, category, strip_actions(text), truth


def score(pairs):
    """Micro precision, recall and F1 over (predicted, true) marker sets."""
    tp = sum(len(p & t) for p, t in pairs)
    fp = sum(len(p - t) for p, t in pairs)
    fn = sum(len(t - p) for p, t in pairs)
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return precision, recall, f1, tp, fp, fn


def select(candidates, cutoff, per_clause):
    """Markers kept at a cutoff, given every (clause, signature, score) candidate."""
    by_clause: dict[int, list[tuple[float, str]]] = {}
    for m in candidates:
        by_clause.setdefault(m.clause_index, []).append((m.score, m.signature))
    kept = set()
    for scored in by_clause.values():
        for s, signature in scored[:per_clause]:
            if s >= cutoff:
                kept.add(signature)
    return kept


async def sweep(name, everything, cutoffs, limits):
    """Score an interpreter that returns every candidate, in score order, per clause."""
    genes = list(labelled_genes())
    candidates = [(await everything.interpret(prose)).inserted for _, _, prose, _ in genes]
    marked = [i for i, g in enumerate(genes) if g[3]]
    unmarked = [i for i, g in enumerate(genes) if not g[3]]

    print(f"== {name} ==")
    print(f"{len(genes)} genes: {len(marked)} carry hand-placed markers, {len(unmarked)} do not")
    print(f"{sum(len(genes[i][3]) for i in marked)} hand-placed markers in total\n")
    print("per_clause  cutoff  precision  recall   F1    TP  FP  FN   markers on unmarked genes")
    best = {}
    for k in limits:
        for c in cutoffs:
            pairs = [(select(candidates[i], c, k), genes[i][3]) for i in marked]
            p, rec, f1, tp, fp, fn = score(pairs)
            loose = sum(len(select(candidates[i], c, k)) for i in unmarked)
            print(f"{k:>10}  {c:6.2f}  {p:9.2f}  {rec:6.2f}  {f1:5.2f}  {tp:3d} {fp:3d} {fn:3d}   {loose}")
            if f1 > best.get(k, (0.0, None))[0]:
                best[k] = (f1, c)
        print()

    k, (f1, c) = max(best.items(), key=lambda kv: kv[1][0])
    print(f"Best: per_clause={k}, cutoff={c:.2f}, F1={f1:.2f}\n")

    tally = Counter()
    for i in marked:
        predicted, truth = select(candidates[i], c, k), genes[i][3]
        for sig in predicted & truth:
            tally[(sig, "tp")] += 1
        for sig in predicted - truth:
            tally[(sig, "fp")] += 1
        for sig in truth - predicted:
            tally[(sig, "fn")] += 1
    print(f"{'marker':26s}  TP  FP  FN")
    for sig in CODE.signatures:
        tp, fp, fn = (tally[(sig, x)] for x in ("tp", "fp", "fn"))
        if tp or fp or fn:
            print(f"{sig:26s} {tp:3d} {fp:3d} {fn:3d}")

    print("\nDisagreements at the best setting:")
    for i in marked:
        predicted, truth = select(candidates[i], c, k), genes[i][3]
        if predicted != truth:
            index, category, prose, _ = genes[i]
            print(f"  archetype {index}, {category}")
            print(f"      prose:     {prose[:140]}")
            print(f"      authors:   {sorted(truth)}")
            print(f"      expressed: {sorted(predicted)}")
    print()


class _NoThinking:
    """Calls the model with thinking off and without the reasoning fallback."""

    def __init__(self, llm):
        self._llm = llm

    async def generate(self, **kwargs):
        return await self._llm.generate(**kwargs, thinking=False, reasoning_fallback=False)


async def llm_report(model, base_url, backend, out=None, api_key=None):
    from bear.llm import LLM, LLMBackend

    keys = {"api_key": api_key} if api_key else {}
    llm = LLM(backend=LLMBackend(backend), model=model, base_url=base_url, **keys)
    interpreter = LLMInterpreter(CODE, _NoThinking(llm))
    genes = [g for g in labelled_genes() if g[3]]
    pairs, rows = [], []
    for index, category, prose, truth in genes:
        result = await interpreter.interpret(prose)
        # Conditions ([!on(...)]) say when a gene acts, and the authors never wrote
        # any, so they are reported apart and left out of the score.
        conditions = sorted(m.signature for m in result.inserted if m.signature.startswith("[!on("))
        predicted = {m.signature for m in result.inserted if not m.signature.startswith("[!on(")}
        pairs.append((predicted, truth))
        rows.append({"archetype": index, "category": category, "prose": prose,
                     "authors": sorted(truth), "expressed": sorted(predicted), "conditions": conditions,
                     "text": result.text, "rejected": list(result.rejected),
                     "discarded": result.discarded})
    p, rec, f1, tp, fp, fn = score(pairs)
    discarded = sum(bool(r["discarded"]) for r in rows)
    print(f"== llm ({model}) ==\nprecision {p:.2f}, recall {rec:.2f}, F1 {f1:.2f}  "
          f"(TP {tp}, FP {fp}, FN {fn}, discarded replies {discarded}/{len(genes)})\n")

    tally = Counter()
    for predicted, truth in pairs:
        for sig in predicted & truth:
            tally[(sig, "tp")] += 1
        for sig in predicted - truth:
            tally[(sig, "fp")] += 1
        for sig in truth - predicted:
            tally[(sig, "fn")] += 1
    print(f"{'marker':26s}  TP  FP  FN")
    for sig in CODE.signatures:
        tp_, fp_, fn_ = (tally[(sig, x)] for x in ("tp", "fp", "fn"))
        if tp_ or fp_ or fn_:
            print(f"{sig:26s} {tp_:3d} {fp_:3d} {fn_:3d}")

    print("\nDisagreements and discarded replies:")
    for r in rows:
        if r["authors"] != r["expressed"] or r["discarded"]:
            print(f"  archetype {r['archetype']}, {r['category']}")
            print(f"      prose:     {r['prose'][:140]}")
            print(f"      authors:   {r['authors']}")
            print(f"      expressed: {r['expressed']}")
            if r["discarded"]:
                print(f"      discarded: {r['discarded']}")
            if r["rejected"]:
                print(f"      rejected:  {r['rejected']}")
    if out:
        import json
        with open(out, "w") as fh:
            json.dump({"model": model, "backend": backend, "precision": p, "recall": rec, "f1": f1,
                       "tp": tp, "fp": fp, "fn": fn, "discarded": discarded, "genes": rows}, fh, indent=2)
        print(f"\nSaved {out}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--interpreter", choices=["embedding", "entailment", "llm"], default="embedding")
    parser.add_argument("--model", default=None,
                        help=f"cross-encoder for entailment (default {DEFAULT_NLI}), or the LLM for llm")
    parser.add_argument("--base-url", default=None, help="LLM endpoint, for --interpreter llm")
    parser.add_argument("--backend", choices=["ollama", "openai"], default="ollama",
                        help="LLM backend for --interpreter llm. openai covers vLLM and other "
                             "OpenAI-compatible servers.")
    parser.add_argument("--out", default=None, help="Write per-gene LLM results to this JSON file.")
    parser.add_argument("--api-key-env", default=None, dest="api_key_env",
                        help="Name of the environment variable that holds the server's API key. "
                             "Without it the OpenAI backend sends OPENAI_API_KEY, which is OpenAI's own key.")
    parser.add_argument("--env-file", default=None, dest="env_file",
                        help="A .env file to read before looking the key up, such as the repository root's.")
    args = parser.parse_args()
    api_key = None
    if args.env_file:
        from dotenv import load_dotenv
        load_dotenv(args.env_file)
    if args.api_key_env:
        import os
        api_key = os.environ.get(args.api_key_env)
        if not api_key:
            raise SystemExit(f"{args.api_key_env} is not set")

    all_markers = len(CODE.meanings)
    if args.interpreter == "embedding":
        everything = EmbeddingInterpreter(CODE, get_embedder(), radius=-1.0, max_per_clause=all_markers)
        asyncio.run(sweep("embedding (bge-base)", everything,
                          [round(0.40 + 0.02 * i, 2) for i in range(26)], (1, 2, 3)))
    elif args.interpreter == "entailment":
        model = args.model or DEFAULT_NLI
        everything = EntailmentInterpreter(CODE, cross_encoder_nli(model), threshold=0.0,
                                           max_per_clause=all_markers)
        asyncio.run(sweep(f"entailment ({model})", everything,
                          [round(0.05 * i, 2) for i in range(1, 20)], (1, 2, 3)))
    else:
        asyncio.run(llm_report(args.model or "qwen3.8:27b", args.base_url, args.backend, args.out, api_key))


if __name__ == "__main__":
    main()
