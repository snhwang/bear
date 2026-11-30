# Maintenance and migration

## Install by task

The four base dependencies are PyYAML, NumPy, Pydantic and python-dotenv.
Install from the repository root:

```sh
python -m pip install -e .                 # BM25, remote embeddings, core models
python -m pip install -e ".[dev]"         # full core test dependencies and tools
python -m pip install -e ".[parlor]"      # one demo, including PDF and TTS support
python -m pip install -e ".[all,dev]"     # all backends, demos and development
python -m pytest
```

Requirements files reference extras from `pyproject.toml`; they must also be
installed from the repository root. `requirements.txt` selects the core;
`requirements-dev.txt` selects `all,dev`. The example requirement files select
their named demo extras. `all` excludes the development tools, which remain
opt-in. The obsolete `google-generativeai` SDK and unused pygame dependency
are no longer installed. Gemini uses `google-genai`.

On Windows, create an isolated Conda environment with a supported Python:

```sh
conda create -n bear-dev -c conda-forge python=3.11 pip
conda activate bear-dev
python -m pip install -e ".[all,dev]"
conda env config vars set PYTHONUTF8=1
```

Reactivate after setting environment variables. In VS Code choose the
`bear-dev` Python interpreter. Install `.[notebooks]` for an ipykernel. Model
weights download on first semantic retrieval; LLM generation requires a local
server or the selected provider's credentials. `uv.lock` records a universal
resolution; regenerate it with `uv lock` after changing dependency groups.

## Retrieval compatibility profiles

`Config(compatibility_profile=...)` names a bundle of retrieval conventions:

| Profile | Restored switches |
| --- | --- |
| `current` | none; common salience and admission behavior |
| `0.4.0` | flat backfill, dropped rows, backend tie order |
| `0.4.1` | dropped rows, backend tie order |
| `0.4.2`, `0.4.3`, `0.4.4` | none of the nine legacy switches |
| `legacy` | all nine switches, for pre-switch audit conventions |

Historical profiles retain backend-specific salience and candidate-pool
behavior from before the common salience fix. These profiles describe retrieval
conventions, not complete emulation of an older package, loader or provider SDK.
An explicitly supplied `restore_*` argument overrides its profile. Unknown
profiles raise. Choose a profile when constructing a Config; changing a profile
attribute after construction does not re-resolve the other fields.

```python
from bear import Config

config = Config(compatibility_profile="0.4.1", restore_tie_order=False)
```

Environment configuration accepts `BEAR_COMPATIBILITY_PROFILE`,
`BEAR_RETRIEVAL_POOL` and the `BEAR_RESTORE_*` flags. Existing explicit switches
remain supported. Audit writers serialize all resolved switches. In audit
records a missing individual switch retains the historical replay inference,
even if another tool has added profile metadata to the record. This is different
from constructing a new Config from a profile. Older records without profile
metadata use `legacy` for behaviors that predate the profiles.

## Code boundaries and public imports

- `bear.embeddings`: model loading and the in-memory query embedding cache.
- `bear.retrieval.index`: index construction, mutation and item-delta bookkeeping.
- `bear.retrieval.cache`: vector persistence and embedding cache identity.
- `bear.retrieval.relationships`: conflict resolution and prerequisite closure.
- `bear.retriever`: candidate search, scoring and pipeline orchestration.
- `bear.synthesis`: observing/evaluating coverage and generating instructions.
- `bear.approval`: approval queues for synthesized instructions.
- `bear.genetics.breeding`: recombination, mutation and breeding configuration.
- `bear.genetics.expression`: dominance and phenotype expression.
- `bear.evolution`: lifecycle and observe/evaluate/generate/approve/write orchestration.

`bear.retriever.Embedder` and the existing `bear.evolution` imports remain aliases
for compatibility. `bear` and `bear.genetics` resolve public exports lazily.
Importing `bear.core` does not load twins, populations, evolution orchestration
or optional provider/ML packages. Genetics helpers import genetics implementation
directly. Expression caches are cleared by corpus add/replace/remove, and their
keys include registry contents so changed dominance rules cannot reuse a cached
phenotype. Use the corpus mutation methods instead of editing stored instructions
in place.

## Local retrieval observers

```python
events = []
unsubscribe = retriever.subscribe(events.append)
retriever.retrieve("What should I do?", context)
unsubscribe()  # safe to call more than once
```

Each `Evolution` instance subscribes only to its own retriever. Starting or
stopping another instance leaves it alone. The global `set_log_handler` API
remains an application-wide hook and receives one event per retrieval; evolution
does not replace it or restore an outdated handler when it stops. Subscriber
callbacks run outside the subscription lock and may unsubscribe themselves.

## Backend behavior and audits

Current retrieval applies item salience weighting and the `min_salience` floor
on every backend. An item's own half-life overrides the context default. With
no `now`, salience is unchanged. Mandatory instructions and mandatory items
are exempt. NumPy additionally prefilters below-floor rows before computing
similarity. Other backends use a common filtering pass. Narrowed queries fetch
enough candidates to avoid losing eligible results to a fixed overfetch window.

An audited retrieval is reconstructed at its instruction version and item
version, including the item metadata used in scoring. The replay cache includes
both versions. Item-only corpora need no instruction snapshot. Missing or
inconsistent item deltas are reported as differences rather than skipped.
Historical logs without item-version fields continue to use their full corpus
snapshots. Remote/custom embedders and redacted records retain explicit skip
reasons because their original vectors or text cannot be reconstructed.

Gemini translates OpenAI-format function declarations to the official SDK's
`parameters_json_schema`, preserving nested parameter schemas. Proposed calls
return names, argument dictionaries and ids; mixed text/call responses are
supported. Automatic SDK tool execution is disabled, and the async client is
closed after requests. The host remains responsible for gating and execution.
