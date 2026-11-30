"""Contracts for compatibility profiles, package layers and local observers."""

import json
import subprocess
import sys

import pytest

from bear import Config, Context, Corpus, Instruction, InstructionType, Retriever
from bear.compatibility import RESTORE_FIELDS, replay_config


@pytest.mark.parametrize(
    "profile,enabled",
    [
        ("current", set()),
        (
            "0.4.0",
            {"restore_flat_backfill", "restore_dropped_rows", "restore_tie_order"},
        ),
        ("0.4.1", {"restore_dropped_rows", "restore_tie_order"}),
        ("0.4.2", set()),
        ("0.4.3", set()),
        ("0.4.4", set()),
        ("legacy", set(RESTORE_FIELDS)),
    ],
)
def test_profiles_have_explicit_historical_defaults(profile, enabled):
    cfg = Config(compatibility_profile=profile)
    assert {name for name in RESTORE_FIELDS if getattr(cfg, name)} == enabled
    assert Config(**cfg.model_dump()).model_dump() == cfg.model_dump()


def test_explicit_switches_override_profile_and_environment_can_select_it(monkeypatch):
    cfg = Config(compatibility_profile="legacy", restore_tie_order=False)
    assert cfg.restore_flat_backfill and not cfg.restore_tie_order
    monkeypatch.setenv("BEAR_COMPATIBILITY_PROFILE", "0.4.1")
    monkeypatch.setenv("BEAR_RESTORE_TIE_ORDER", "0")
    assert Config.from_env().restore_dropped_rows
    assert not Config.from_env().restore_tie_order


def test_unknown_profile_is_rejected():
    with pytest.raises(ValueError):
        Config(compatibility_profile="future")


def test_replay_keeps_missing_old_flags_and_explicit_new_flags():
    assert all(replay_config({})[name] for name in RESTORE_FIELDS)
    cfg = replay_config({"restore_tie_order": False})
    assert not cfg["restore_tie_order"] and cfg["restore_dropped_rows"]
    recorded = Config().model_dump(mode="json")
    assert not any(replay_config(recorded)[name] for name in RESTORE_FIELDS)


@pytest.mark.parametrize(
    "statement,forbidden",
    [
        (
            "import bear",
            ["bear.retriever", "bear.twin", "bear.evolution", "bear.population"],
        ),
        (
            "from bear.core import Corpus, Retriever",
            ["bear.twin", "bear.evolution", "bear.synthesis", "bear.population"],
        ),
        (
            "from bear.genetics import BreedingConfig, breed",
            ["bear.twin", "bear.evolution", "bear.population"],
        ),
    ],
)
def test_imports_respect_package_layers(statement, forbidden):
    code = statement + "; import json,sys; print(json.dumps(sorted(sys.modules)))"
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    imported = set(json.loads(result.stdout))
    assert not (set(forbidden) & imported)
    assert not ({"torch", "sentence_transformers", "openai", "anthropic"} & imported)


def _retriever():
    corpus = Corpus()
    corpus.add(
        Instruction(id="a", type=InstructionType.DIRECTIVE, content="Speak plainly")
    )
    r = Retriever(corpus, embedding_model="hash")
    r.build_index()
    return r


@pytest.mark.parametrize("stop_first", [0, 1])
def test_evolution_observers_are_local_and_stop_independently(stop_first):
    from bear.evolution import Evolution

    retrievers = [_retriever(), _retriever()]
    observers = [Evolution(r, r.corpus) for r in retrievers]
    for observer in observers:
        observer.start()
        observer.start()
    try:
        retrievers[0].retrieve("first", Context())
        assert [o.stats["observations_buffered"] for o in observers] == [1, 0]
        observers[stop_first].stop()
        for r in retrievers:
            r.retrieve("second", Context())
        expected = [1, 0]
        expected[1 - stop_first] += 1
        assert [o.stats["observations_buffered"] for o in observers] == expected
    finally:
        for observer in observers:
            observer.stop()


def test_stopping_evolution_does_not_restore_an_outdated_global_handler():
    from bear.evolution import Evolution
    from bear.logging import set_log_handler

    r = _retriever()
    evo = Evolution(r, r.corpus)
    old, new = [], []
    set_log_handler(old.append)
    evo.start()
    set_log_handler(new.append)
    evo.stop()
    try:
        r.retrieve("test", Context())
        assert not old and len(new) == 1
    finally:
        set_log_handler(None)


def test_subscription_can_remove_itself_and_unsubscribe_is_idempotent():
    r = _retriever()
    received = []

    def handler(event):
        received.append(event)
        unsubscribe()

    unsubscribe = r.subscribe(handler)
    r.retrieve("first", Context())
    r.retrieve("second", Context())
    unsubscribe()
    assert [e.query for e in received] == ["first"]


def test_backend_callback_does_not_keep_a_retriever_alive():
    import weakref

    r = _retriever()
    reference = weakref.ref(r)
    backend = r._backend
    del r
    assert reference() is None
    # A separately retained backend can still order ties after its owner exits.
    assert backend.tie_order([1, 0]) == [1, 0]


def test_expression_cache_tracks_corpus_and_registry_mutations():
    from bear.genetics import express
    from bear.models import Dominance, GeneLocus, LocusRegistry

    r = _retriever()
    registry = LocusRegistry(
        loci=[GeneLocus(name="trait", dominance=Dominance.HAPLOID)]
    )
    first = express(r.corpus, registry)
    assert express(r.corpus, registry) is first
    changed = Instruction(
        id="b", type=InstructionType.DIRECTIVE, content="Ask questions"
    )
    r.corpus.add(changed)
    assert {i.id for i in express(r.corpus, registry)} == {"a", "b"}
    r.corpus.remove("a")
    assert [i.id for i in express(r.corpus, registry)] == ["b"]
    previous = express(r.corpus, registry)
    registry.loci[0].dominance = Dominance.CODOMINANT
    assert express(r.corpus, registry) is not previous
