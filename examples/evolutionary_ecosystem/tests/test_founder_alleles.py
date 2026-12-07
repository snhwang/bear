"""Founders built from a reviewed founder file (BEAR_FOUNDER_ALLELES)."""

from __future__ import annotations

import asyncio
import json
import random
import sys
from pathlib import Path

import pytest

_SERVER = Path(__file__).resolve().parents[1] / "server"
if str(_SERVER) not in sys.path:
    sys.path.insert(0, str(_SERVER))

import gene_engine as ge  # noqa: E402


@pytest.fixture(autouse=True)
def clear_founders():
    ge.configure_founder_alleles(None)
    yield
    ge.configure_founder_alleles(None)


def founders(seed):
    return asyncio.run(ge.generate_npc_genes(None, random.Random(seed)))


def write(tmp_path, rows):
    path = tmp_path / "founders.json"
    path.write_text(json.dumps({"model": "test", "alleles": rows}))
    return path


def test_pool_holds_each_founder_source_once():
    pool = ge.founder_allele_pool()
    texts = [a["text"] for a in pool]
    assert len(texts) == len(set(texts))
    sources = {s.split("[")[0] for a in pool for s in a["sources"]}
    assert sources == {"gene_bank", "mating", "fallback"}
    assert all(a["category"] != "mating" or a["sources"][0].startswith(("mating", "fallback")) for a in pool)


def test_founder_file_replaces_alleles_without_changing_the_draws(tmp_path):
    plain = founders(3)
    rows = [{"text": a["text"], "interpreted": a["text"].split("[!")[0].strip() + " [!flee]."}
            for a in ge.founder_allele_pool()]
    path = write(tmp_path, rows)
    assert ge.configure_founders_from_env({"BEAR_FOUNDER_ALLELES": str(path)}) == str(path)
    replaced = founders(3)
    mapping = {r["text"]: r["interpreted"] for r in rows}
    # Founders carry their locus's condition on top of the file's text.
    original = {ge.with_founder_condition(a["category"], a["text"]): a["text"]
                for a in ge.founder_allele_pool()}
    assert replaced == {cat: ge.with_founder_condition(cat, mapping[original[text]])
                        for cat, text in plain.items()}
    source = ge.founder_alleles_source()
    assert source["path"] == str(path) and len(source["sha256"]) == 64


def test_alleles_missing_from_the_file_stay_as_written(tmp_path):
    pool = ge.founder_allele_pool()
    path = write(tmp_path, [{"text": pool[0]["text"], "interpreted": "Changed."}])
    ge.configure_founders_from_env({"BEAR_FOUNDER_ALLELES": str(path)})
    genes = founders(5)
    texts = ["Changed.", *(a["text"] for a in pool)]
    assert all(text in {ge.with_founder_condition(cat, t) for t in texts} for cat, text in genes.items())


def test_a_marker_outside_the_table_is_refused(tmp_path):
    text = ge.founder_allele_pool()[0]["text"]
    path = write(tmp_path, [{"text": text, "interpreted": "Hums a tune [!sing]."}])
    with pytest.raises(ValueError):
        ge.load_founder_alleles(path)


def test_no_variable_means_no_replacement():
    assert ge.configure_founders_from_env({}) is None
    assert ge.founder_alleles_source() is None
    assert founders(3) == founders(3)
