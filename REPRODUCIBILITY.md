# Reproducibility in this checkout

## Install and run tests

Run these commands from the repository root with Python 3.11 or later:

```sh
python -m pip install -e ".[all,dev]"
python -m pytest
python -m build
```

The test suite uses offline doubles for LLM providers. Semantic retrieval tests
load `BAAI/bge-base-en-v1.5`; its first use downloads model weights. Tests using
`examples/hermes/corpus` and `examples/npc_tavern` skip because these example
corpora are not shipped here. API keys are unnecessary for these checks.

For a smaller test installation use `.[dev]`. Optional backend tests may skip
when that backend is not installed. The core installation `pip install -e .`
provides BM25 and remote retrieval without an in-process embedding model.

## Included examples and evaluations

```sh
python examples/customer_support/demo.py
python examples/pet_sim/run.py
python examples/evolutionary_ecosystem/run.py --help
python examples/bear_parlor/parlor.py --help
```

Install the relevant demo extra first (`parlor`, `pet-sim`, or `ecosystem`).
Generation needs the selected provider's credentials or a running local model
server. The ecosystem evaluation scripts are included in
`examples/evolutionary_ecosystem/eval/`; their harness and each script document
seeds, output files and model requirements. Large simulations are opt-in runs,
not part of pytest. Instructions are supplied in each example's `instructions`
directory, except the ecosystem, which builds its gene corpus programmatically.

## Replaying an audit

```sh
python -m bear verify-audit path/to/session.jsonl
```

Retrieval replay reconstructs both instruction and item versions, including
item additions, removals and metadata changes. Item deltas are re-digested
before use. Redacted records and custom embedders are reported as skipped;
missing or inconsistent item deltas report a difference. Old snapshots without
item versioning remain readable. Record explicit seeds, model identities,
sampling settings and embedding configuration for reproducible experiments.

Use `Config(compatibility_profile="0.4.1")` when reproducing that version's
retrieval conventions. See [profile precedence](design/maintenance.md).

## Historical paper material

The [archived inventory](design/reproducibility-archive.md) preserves the original
research commands, models and result descriptions. `paper/evaluation/`, its
saved results and session logs, and scripts such as
`experiments/brainteaser_eval.py` and `experiments/download_brainteaser.py` are
not present. The four BRAINTEASER JSON datasets are included under `experiments/`,
but this checkout cannot rerun those missing experiment drivers. Obtain the
corresponding research artifacts before following archived commands.
