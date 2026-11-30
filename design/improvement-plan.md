# Reliability and maintenance plan

Branch: `bear-anand`. Preserve existing public imports, current retrieval
defaults, mandatory instructions, ownership gates, and replay of older logs.
Use `bear-dev` for validation. Do not require live provider credentials for tests.

## 1. Correctness and regression coverage

- [x] Preserve the supplied configuration throughout LLM auto-detection.
  Test local failure with cloud fallback disabled, enabled fallback, environment
  disagreement, and explicit configured backends.
- [x] Normalize incremental batches by id, rebuild when any indexed id changes,
  and keep corpus, vectors, metadata and item digests synchronized. Test mixed
  update/add batches, duplicate ids, changed ownership, and equality to rebuilds.
- [x] Implement Gemini function declarations and response tool calls with the
  official SDK, retaining arguments and call ids. Cover text-only, tool-only,
  mixed responses, usage, and resource cleanup with offline SDK doubles.
- [x] Reconstruct the item set for each audited retrieval, cache by instruction
  and item versions, support item-only logs, and report missing/tampered deltas
  explicitly. Test add, remove, reinforcement, revision, and historical logs.
- [x] Enforce fading and minimum salience in the common retrieval layer. Keep
  NumPy's prefilter optimization, protect mandatory items, and avoid candidate
  starvation on backends without filtering. Parameterize across NumPy, BM25,
  FAISS, Chroma and an unfiltered test backend.

## 2. Module boundaries and compatibility

- [x] Separate model loading from retrieval, vector caching from ranking, and
  relationship resolution from candidate search. Retain compatibility imports
  and method entry points used by applications and existing tests.
- [x] Separate instruction synthesis, breeding, phenotype expression and approval
  from evolution orchestration. Preserve `bear.evolution` imports. Invalidate
  expression caches when a corpus changes.
- [x] Add named historical compatibility profiles and one source for old-log
  defaults. Keep explicit `restore_*` overrides for prior users and experiments;
  validate profile names and document precedence and supported versions.
- [x] Replace eager top-level exports with lazy public exports. Verify core-only
  imports do not load agents, genetics, population or optional ML providers.
- [x] Add per-retriever subscriptions. Evolution subscribes only to its retriever;
  starting/stopping instances in any order must not replace another observer.
  Keep the global logging callback as a backwards-compatible application hook.

## 3. Dependencies and documentation

- [x] Make `pyproject.toml` authoritative. Keep the default install small, provide
  focused test/development, evaluation and demo extras, and make requirements
  files reference extras rather than duplicate package lists. Remove unused SDKs
  and duplicate packages. Update the lock file to the final metadata.
- [x] Repair composed guidance/tool examples and `Context.user_role` spellings.
  Supply the missing composer quota design document. Mark archived paper scripts
  and datasets as unavailable rather than presenting runnable local commands.
- [x] Document compatibility profiles, observer lifecycle, backend-independent
  salience, Gemini tools, item replay, installation and Windows/Conda workflows.

## 4. Completion checks

- [x] Run focused regressions after each behavior change, then the full suite.
- [x] Validate module imports in clean subprocesses and minimal installation.
- [x] Build wheel and source distribution; validate extras/requirements metadata.
- [x] Check documentation links and runnable repository commands.
- [x] Check final diff, whitespace, package consistency and clean generated-file
  handling. Record actual results and any external integration limits below.

## Validation record

Baseline from environment setup: 1,216 passed, 77 skipped (example corpora absent),
3 warnings. No dependency conflicts.

Final validation on `bear-anand`:

- Full suite: **1,261 passed, 77 skipped, no warnings**. The 77 skips still
  correspond to the missing Hermes starter corpus and NPC example. This adds
  45 passing regression cases to the original baseline.
- Focused correctness checks passed before module extraction; the full suite
  also covers the extracted implementations, historical replay conventions,
  cross-backend salience, observer isolation, import boundaries and cache lifetime.
- Real installed Gemini SDK schema validation passed with an offline client;
  tool-only/mixed responses, usage and client cleanup are covered without API keys.
- Wheel and source distribution build successfully. A fresh venv installed only
  the wheel and its four base dependencies: BM25, composition, every public export
  and item audit replay passed, with no Torch, sentence-transformers, Chroma,
  FAISS, ITR or provider SDK installed. Its `pip check` passed.
- `uv lock --check` resolves the 207-package universal lock without changes.
  The full development environment's `pip check` passes.
- All four included demo entry points accept `--help`. The customer-support
  example's stale `bare` import was repaired during this check.
- All 144 tracked/new Python files parse; undefined-name checks pass. Current
  documentation links resolve, and `git diff --check` reports no whitespace errors.
- Refactored `retriever.py` is about 1,170 lines (previously 2,295), and
  `evolution.py` is 330 lines (previously 2,174). Implementation code moved to
  focused modules; public imports remain compatible.

Authenticated provider calls, live Hermes hosting and long-running simulation
experiments were not run. Their SDK contracts, core behavior and entry-point
imports were checked locally. Historical paper commands remain explicitly
archived because their driver scripts and results are absent from this checkout.

Two additional lifecycle cases found during implementation were fixed: re-adding
rows after emptying an index, and recording the first incremental item baseline.
The backend tie-order callback now holds a weak reference to its retriever so
cache warnings are emitted at the owning object's disposal rather than during
an unrelated later garbage-collection pass.
