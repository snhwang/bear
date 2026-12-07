#!/usr/bin/env python3
"""Interpret every founder allele against the ecosystem's marker table.

Founders draw their genes from three pools: the gene bank (every locus but
mating), the curated mating genes, and the fallback genes. Interpret mode
re-expresses markers only after a rewrite, so founders would otherwise keep the
markers their authors placed by hand, some of which contradict the table (the
gene bank uses [!challenge(nearest)] for fighting predators, which in this
simulation attacks kin).

This script interprets each distinct founder allele once, exactly as interpret
mode would (the LLM interpreter, thinking off), and reports every allele whose
markers change. The output is for review before any run uses it. Replies are
not fully repeatable even at temperature 0, so the reviewed file, not a fresh
interpretation, is what runs should load.

Run from the repo root:
    python examples/evolutionary_ecosystem/analysis/interpret_founders.py \\
        --backend openai --model Qwen3.8-27B --base-url http://localhost:8355/v1 \\
        --out founders_interpreted.json

Through a server whose key is not OpenAI's, naming the variable that holds it:
    python examples/evolutionary_ecosystem/analysis/interpret_founders.py \\
        --backend openai --model MODEL --base-url URL \\
        --env-file .env --api-key-env KEY_VARIABLE --out founders_interpreted.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(".")))

from bear.llm import LLM, LLMBackend  # noqa: E402
from bear.markers import parse_actions  # noqa: E402
from examples.evolutionary_ecosystem.server import gene_engine as ge  # noqa: E402

CODE_SIGNATURES = set(ge.ECOSYSTEM_MARKER_CODE.signatures)


def signatures(text: str) -> list[str]:
    return [text[s:e] for s, e in (m.span for m in parse_actions(text))]


async def interpret_all(llm) -> list[dict]:
    interpreter = ge.build_marker_interpreter(None, llm, environ={"BEAR_MARKER_INTERPRETER": "llm"})
    rows = []
    for entry in ge.founder_allele_pool():
        result = await interpreter.interpret(entry["text"])
        before = signatures(entry["text"])
        after = [m.signature for m in result.inserted]
        rows.append({
            **entry,
            "interpreted": result.text,
            "markers_before": before,
            "markers_after": after,
            "outside_code_lost": sorted(set(before) - CODE_SIGNATURES),
            "lost": sorted(set(before) & CODE_SIGNATURES - set(after)),
            "gained": sorted(set(after) - set(before)),
            "discarded": result.discarded,
            "rejected": list(result.rejected),
        })
        print(f"  {len(rows):3d} {entry['category']:17s} before {before}  after {after}", flush=True)
    return rows


def report(rows: list[dict]) -> None:
    changed = [r for r in rows if r["lost"] or r["gained"] or r["outside_code_lost"]]
    print(f"\n{len(rows)} distinct founder alleles, {len(changed)} would change, "
          f"{sum(bool(r['discarded']) for r in rows)} replies discarded\n")
    lost, gained = Counter(), Counter()
    for r in rows:
        lost.update(r["lost"])
        gained.update(r["gained"])
    print(f"{'marker':26s} lost gained")
    for sig in sorted(set(lost) | set(gained)):
        print(f"{sig:26s} {lost[sig]:4d} {gained[sig]:6d}")
    outside = Counter(s for r in rows for s in r["outside_code_lost"])
    if outside:
        print(f"\nmarkers outside the table, dropped by interpretation: {dict(outside)}")

    breed_lost = [r for r in rows if any(m.startswith("[!breed(") for m in r["lost"])
                  and not any(m.startswith("[!breed(") for m in r["markers_after"])]
    if breed_lost:
        print("\nWARNING: these alleles lose [!breed(nearest)]. A creature without it never breeds.")
        for r in breed_lost:
            print(f"  {r['sources']}: {r['text'][:120]}")

    print("\nEvery change, for review:")
    for r in changed:
        print(f"\n  {r['category']}  {r['sources']}")
        print(f"     original:    {r['text']}")
        print(f"     interpreted: {r['interpreted']}")
        if r["discarded"]:
            print(f"     discarded:   {r['discarded']}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--backend", choices=["ollama", "openai"], default="ollama")
    parser.add_argument("--model", default="qwen3.8:27b")
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--api-key-env", default=None, dest="api_key_env",
                        help="Name of the environment variable that holds the server's API key. "
                             "Without it the OpenAI backend sends OPENAI_API_KEY, which is OpenAI's own key.")
    parser.add_argument("--env-file", default=None, dest="env_file",
                        help="A .env file to read before looking the key up, such as the repository root's.")
    parser.add_argument("--out", required=True, help="JSON file for every allele, before and after")
    args = parser.parse_args()

    if args.env_file:
        try:
            from dotenv import load_dotenv
        except ImportError:
            raise SystemExit("--env-file needs python-dotenv")
        load_dotenv(args.env_file)
    keys = {}
    if args.api_key_env:
        key = os.environ.get(args.api_key_env)
        if not key:
            raise SystemExit(f"{args.api_key_env} is not set")
        keys["api_key"] = key
    llm = LLM(backend=LLMBackend(args.backend), model=args.model, base_url=args.base_url, **keys)
    rows = asyncio.run(interpret_all(llm))
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"model": args.model, "base_url": args.base_url, "alleles": rows}, indent=2))
    report(rows)
    print(f"\nSaved {args.out}")


if __name__ == "__main__":
    main()
