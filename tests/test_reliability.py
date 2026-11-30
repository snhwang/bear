"""Regression coverage for configuration, index mutations and item retrieval."""

import asyncio
import sys
from types import SimpleNamespace

import pytest

from bear import Auditor, Config, Context, Corpus, Instruction, InstructionType
from bear import JsonlSink, Retriever, verify_audit_log
from bear.config import EmbeddingBackend, LLMBackend
from bear.items import ITEM_FACET, item
from bear.ownership import owner_tag


def test_from_config_keeps_cloud_refusal_when_environment_allows_it(monkeypatch):
    import bear.llm as module

    attempts = []

    def create(backend, *args, **kwargs):
        attempts.append(backend)
        return SimpleNamespace(is_available=lambda: backend == LLMBackend.OPENAI)

    monkeypatch.setattr(module, "_create_backend", create)
    monkeypatch.setattr(
        module.LLM, "_probe_ollama", staticmethod(lambda: (False, [], "", None))
    )
    monkeypatch.setenv("BEAR_LLM_ALLOW_CLOUD_FALLBACK", "1")
    cfg = Config(llm_backend=LLMBackend.OLLAMA, llm_allow_cloud_fallback=False)
    with pytest.raises(RuntimeError, match="cloud fallback is off"):
        module.LLM.from_config(cfg)
    assert attempts == [LLMBackend.OLLAMA]


def test_from_config_can_explicitly_allow_fallback(monkeypatch):
    import bear.llm as module

    monkeypatch.setattr(
        module,
        "_create_backend",
        lambda backend, *a, **kw: SimpleNamespace(
            is_available=lambda: backend == LLMBackend.OPENAI
        ),
    )
    monkeypatch.setattr(
        module.LLM, "_probe_ollama", staticmethod(lambda: (False, [], "", None))
    )
    monkeypatch.setenv("BEAR_LLM_ALLOW_CLOUD_FALLBACK", "0")
    cfg = Config(llm_backend=LLMBackend.OLLAMA, llm_allow_cloud_fallback=True)
    assert module.LLM.from_config(cfg).backend_type == LLMBackend.OPENAI


def test_explicit_cloud_provider_does_not_need_fallback_permission(monkeypatch):
    import bear.llm as module

    monkeypatch.setattr(
        module,
        "_create_backend",
        lambda *a, **kw: SimpleNamespace(is_available=lambda: True),
    )
    assert (
        module.LLM.from_config(
            Config(llm_backend=LLMBackend.ANTHROPIC, llm_allow_cloud_fallback=False)
        ).backend_type
        == LLMBackend.ANTHROPIC
    )


def _retriever(instructions, backend=EmbeddingBackend.NUMPY):
    corpus = Corpus()
    corpus.add_many(instructions)
    retriever = Retriever(
        corpus,
        config=Config(
            embedding_model="hash",
            embedding_backend=backend,
            mandatory_tags=[],
            default_threshold=0.0,
        ),
    )
    retriever.build_index()
    return retriever


def _context(owner="a", **kwargs):
    return Context(gate_tags=[ITEM_FACET, owner_tag(owner)], **kwargs)


def test_mixed_add_update_refreshes_content_gates_and_digest(tmp_path):
    previous = item("An old report", "a", id="changed")
    updated = item("A replacement report", "b", id="changed")
    added = item("A second report", "a", id="added")
    grown = _retriever([previous])
    grown.add([updated, added], cache_dir=tmp_path)
    rebuilt = _retriever([updated, added])
    assert grown.size == len(grown.corpus) == 2
    assert grown.item_version == rebuilt.item_version
    for owner in ("a", "b"):
        got = grown.retrieve("report", _context(owner), top_k=Retriever.ALL)
        expected = rebuilt.retrieve("report", _context(owner), top_k=Retriever.ALL)
        assert [(s.id, s.content, s.final_score) for s in got] == [
            (s.id, s.content, s.final_score) for s in expected
        ]


def test_duplicate_new_ids_have_one_row_with_last_definition():
    r = _retriever([item("base", "a", id="base")])
    r.add([item("old", "a", id="duplicate"), item("new", "b", id="duplicate")])
    assert r.size == len(r.corpus) == 2
    assert r._instruction_list[-1].content == "new"
    assert r.item_version == _retriever(list(r.corpus)).item_version


def test_add_after_removing_every_row_starts_a_fresh_backend():
    r = _retriever([item("old", "a", id="old")])
    r.remove("old")
    r.add(item("new", "a", id="new"))
    result = r.retrieve("new", _context(), top_k=Retriever.ALL)
    assert [(s.id, s.content) for s in result] == [("new", "new")]
    assert r._backend._embeddings.shape[0] == 1


def test_first_incremental_items_have_a_replay_baseline(tmp_path):
    r = _retriever([])
    r.add(item("first", "a", id="first"))
    path = tmp_path / "first.jsonl"
    with Auditor([JsonlSink(path)]).turn():
        r.retrieve("first", _context())
    assert [result.status for result in verify_audit_log(path)] == ["match"]


@pytest.mark.parametrize(
    "backend",
    [
        EmbeddingBackend.NUMPY,
        EmbeddingBackend.BM25,
        EmbeddingBackend.FAISS,
        EmbeddingBackend.CHROMADB,
    ],
)
def test_salience_weights_and_floor_are_backend_independent(backend):
    if backend == EmbeddingBackend.FAISS:
        pytest.importorskip("faiss")
    if backend == EmbeddingBackend.CHROMADB:
        pytest.importorskip("chromadb")
    r = _retriever(
        [
            item("The barn burned", "a", id="fresh", created=100, half_life=10),
            item("The barn burned", "a", id="stale", created=0, half_life=10),
        ],
        backend,
    )
    scores = {
        s.id: s.final_score
        for s in r.retrieve("barn", _context(now=100), top_k=Retriever.ALL)
    }
    assert scores["stale"] == pytest.approx(scores["fresh"] / 1024, rel=1e-5)
    assert [s.id for s in r.retrieve("barn", _context(now=100, min_salience=0.5))] == [
        "fresh"
    ]


@pytest.mark.parametrize(
    "backend",
    [
        EmbeddingBackend.NUMPY,
        EmbeddingBackend.BM25,
        EmbeddingBackend.FAISS,
        EmbeddingBackend.CHROMADB,
    ],
)
def test_mandatory_items_keep_their_score_and_survive_the_floor(backend):
    if backend == EmbeddingBackend.FAISS:
        pytest.importorskip("faiss")
    if backend == EmbeddingBackend.CHROMADB:
        pytest.importorskip("chromadb")
    held = item(
        "Never forget the barn",
        "a",
        id="required",
        created=0,
        half_life=1,
        tags=["safety"],
    )
    r = _retriever([held], backend)
    r._config.mandatory_tags = ["safety"]
    ordinary = r.retrieve("barn", _context())[0]
    faded = r.retrieve("barn", _context(now=100, min_salience=0.9))[0]
    assert faded.mandatory
    assert faded.final_score == pytest.approx(ordinary.final_score)


def test_a_backend_without_salience_columns_still_fades_and_filters():
    from bear.backends.embeddings.numpy_backend import NumpyBackend

    class Unfiltered(NumpyBackend):
        @property
        def supports_metadata_filtering(self):
            return False

    r = _retriever(
        [
            item("barn", "a", id="old", created=0, half_life=1),
            item("barn", "a", id="new", created=100, half_life=1),
        ]
    )
    r._backend = Unfiltered()
    r.build_index()
    assert r._backend.salience_at(100, None) is None
    assert [s.id for s in r.retrieve("barn", _context(now=100, min_salience=0.5))] == [
        "new"
    ]


@pytest.mark.parametrize("with_instruction", [False, True])
def test_audit_replays_each_item_version_after_mutations(tmp_path, with_instruction):
    entries = [item("The barn burned", "a", id="a", created=0, half_life=10)]
    if with_instruction:
        entries.append(
            Instruction(
                id="guidance", type=InstructionType.DIRECTIVE, content="Speak plainly"
            )
        )
    r = _retriever(entries)
    path = tmp_path / "items.jsonl"
    auditor = Auditor([JsonlSink(path)])

    def record():
        with auditor.turn():
            r.retrieve("barn", _context(now=100, min_salience=0.2), top_k=Retriever.ALL)

    record()
    r.add(item("The barn burned", "a", id="b", created=100, half_life=10))
    record()
    r.reinforce("a", 100)
    record()
    r.adjust("a", scale=0.0)
    record()
    r.remove("b")
    record()
    r.remove("a")
    record()
    replayed = verify_audit_log(path)
    assert len(replayed) == 6
    assert [(r.status, r.reason) for r in replayed] == [("match", "")] * 6


def test_audit_does_not_hide_missing_item_deltas(tmp_path):
    import json

    r = _retriever([item("barn", "a", id="a")])
    path = tmp_path / "missing.jsonl"
    with Auditor([JsonlSink(path)]).turn():
        r.retrieve("barn", _context())
    records = [json.loads(line) for line in path.read_text().splitlines()]
    records = [entry for entry in records if entry.get("schema") != "bear.items/1"]
    path.write_text("\n".join(json.dumps(entry) for entry in records))
    assert verify_audit_log(path)[0].status == "differs"


@pytest.mark.parametrize(
    "text,calls",
    [
        ("", [("lookup", {"names": ["a", "b"]}, "call-1")]),
        ("Checking.", [("lookup", {}, "call-1"), ("search", {"q": "x"}, "call-2")]),
        ("Hello", []),
    ],
)
def test_gemini_function_round_trip(monkeypatch, text, calls):
    from bear.backends.llm.base import GenerateRequest
    from bear.backends.llm.gemini_backend import GeminiBackend

    captured, closed = {}, []

    async def generate_content(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(
            text=text,
            function_calls=[SimpleNamespace(name=n, args=a, id=i) for n, a, i in calls],
            usage_metadata=SimpleNamespace(
                prompt_token_count=10, candidates_token_count=5
            ),
        )

    async def close():
        closed.append(True)

    sdk_types = SimpleNamespace(
        Content=lambda **kw: kw,
        Part=lambda **kw: kw,
        FunctionDeclaration=lambda **kw: kw,
        Tool=lambda **kw: kw,
        AutomaticFunctionCallingConfig=lambda **kw: kw,
        GenerateContentConfig=lambda **kw: kw,
    )
    genai = SimpleNamespace(
        types=sdk_types,
        Client=lambda **kw: SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(generate_content=generate_content), aclose=close
            )
        ),
    )
    monkeypatch.setitem(sys.modules, "google", SimpleNamespace(genai=genai))
    monkeypatch.setitem(sys.modules, "google.genai", genai)
    schema = {
        "type": "object",
        "properties": {"names": {"type": "array", "items": {"type": "string"}}},
        "required": ["names"],
    }
    request = GenerateRequest(
        user="hi",
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "lookup",
                    "description": "Look up names",
                    "parameters": schema,
                },
            }
        ],
    )
    response = asyncio.run(GeminiBackend(api_key="fake").generate(request))
    declaration = captured["config"]["tools"][0]["function_declarations"][0]
    assert declaration["parameters_json_schema"] == schema
    assert captured["config"]["automatic_function_calling"] == {"disable": True}
    assert response.content == text
    assert [(c.name, c.arguments, c.id) for c in response.tool_calls] == calls
    assert response.usage == {"input_tokens": 10, "output_tokens": 5}
    assert closed == [True]


def test_gemini_closes_the_async_client_when_generation_raises(monkeypatch):
    from bear.backends.llm.base import GenerateRequest
    from bear.backends.llm.gemini_backend import GeminiBackend

    closed = []

    async def fail(**kwargs):
        raise RuntimeError("provider failed")

    async def close():
        closed.append(True)

    genai = SimpleNamespace(
        types=SimpleNamespace(GenerateContentConfig=lambda **kw: kw),
        Client=lambda **kw: SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(generate_content=fail), aclose=close
            )
        ),
    )
    monkeypatch.setitem(sys.modules, "google", SimpleNamespace(genai=genai))
    monkeypatch.setitem(sys.modules, "google.genai", genai)
    with pytest.raises(RuntimeError, match="provider failed"):
        asyncio.run(GeminiBackend(api_key="fake").generate(GenerateRequest()))
    assert closed == [True]


def test_gemini_declarations_validate_with_the_installed_sdk(monkeypatch):
    genai = pytest.importorskip("google.genai")
    from bear.backends.llm.base import GenerateRequest
    from bear.backends.llm.gemini_backend import GeminiBackend

    configs = []

    async def generate_content(**kwargs):
        configs.append(kwargs["config"])
        return SimpleNamespace(text="", function_calls=[])

    async def close():
        pass

    monkeypatch.setattr(
        genai,
        "Client",
        lambda **kw: SimpleNamespace(
            aio=SimpleNamespace(
                models=SimpleNamespace(generate_content=generate_content), aclose=close
            )
        ),
    )
    request = GenerateRequest(
        user="test",
        tools=[
            {
                "type": "function",
                "function": {
                    "name": "lookup",
                    "parameters": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                    },
                },
            }
        ],
    )
    asyncio.run(GeminiBackend(api_key="fake").generate(request))
    assert configs[0].tools[0].function_declarations[0].name == "lookup"
    assert configs[0].automatic_function_calling.disable is True


def test_historical_bm25_item_audits_retain_backend_specific_salience(tmp_path):
    import json

    corpus = Corpus()
    corpus.add_many(
        [
            item("barn", "a", id="old", created=0, half_life=1),
            item("barn", "a", id="new", created=100, half_life=1),
        ]
    )
    r = Retriever(
        corpus,
        config=Config(
            embedding_backend=EmbeddingBackend.BM25, compatibility_profile="0.4.4"
        ),
    )
    r.build_index()
    path = tmp_path / "historical.jsonl"
    with Auditor([JsonlSink(path)]).turn():
        result = r.retrieve("barn", _context(now=100, min_salience=0.9))
    assert {s.id for s in result} == {"old", "new"}
    assert {s.final_score for s in result} == {result[0].final_score}
    assert [s.status for s in verify_audit_log(path)] == ["match"]
    records = [json.loads(line) for line in path.read_text().splitlines()]
    for record in records:
        for retrieval in record.get("retrievals", []):
            retrieval["config"].pop("compatibility_profile", None)
    path.write_text("\n".join(json.dumps(record) for record in records))
    assert [s.status for s in verify_audit_log(path)] == ["match"]
