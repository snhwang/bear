"""BEAR public API, loaded on demand."""

from importlib import import_module

__version__ = "0.4.4"

_EXPORT_GROUPS = {
    "bear.models": (
        "ActionSet",
        "CrossoverMethod",
        "Dominance",
        "GeneLocus",
        "Instruction",
        "InstructionType",
        "LocusRegistry",
        "ScopeCondition",
        "ScoredInstruction",
        "Context",
        "SessionState",
        "collect_actions",
    ),
    "bear.corpus": (
        "Corpus",
        "CorpusLoadError",
    ),
    "bear.config": (
        "Config",
        "EmbeddingBackend",
        "LLMBackend",
    ),
    "bear.retriever": (
        "Retriever",
        "register_embedding_backend",
    ),
    "bear.composer": (
        "Composer",
        "ComposedOutput",
        "CompositionStrategy",
    ),
    "bear.llm": ("LLM",),
    "bear.backends.llm.base": (
        "GenerateRequest",
        "GenerateResponse",
        "Message",
        "ToolCall",
    ),
    "bear.backends.embeddings.base": ("MetadataFilter",),
    "bear.references": (
        "ContentReferences",
        "ImageRef",
        "EntityRef",
        "InstructionRef",
        "extract_references",
        "collect_references",
    ),
    "bear.markers": (
        "ActionMarker",
        "MarkerAction",
        "MarkerHandler",
        "MarkerRegistry",
        "Reference",
        "ReferenceResolution",
        "parse_actions",
        "strip_actions",
        "ConservedUnit",
        "PinnedText",
        "RepairReport",
        "blend_texts",
        "marker_blend",
        "marker_names",
        "merge_pinned",
        "pin_actions",
        "repair_actions",
        "parse_kv_args",
        "coerce_float",
        "coerce_int",
        "coerce_enum",
        "parse_references",
        "resolve_references",
        "reference",
        "EmittedMarker",
        "emit",
    ),
    "bear.marker_code": (
        "MarkerCode",
        "MarkerMeaning",
        "MarkerInterpreter",
        "MarkerInterpretation",
        "InsertedMarker",
        "EmbeddingInterpreter",
        "EntailmentInterpreter",
        "LLMInterpreter",
        "CachedInterpreter",
        "cross_encoder_nli",
    ),
    "bear.provenance": ("Provenance",),
    "bear.logging": (
        "RetrievalEvent",
        "set_log_handler",
    ),
    "bear.audit": (
        "AuditLog",
        "Auditor",
        "AuditWriteError",
        "JsonlSink",
        "ReplayResult",
        "RetrievalTrace",
        "Turn",
        "current_turn",
        "detach",
        "check_generation_models",
        "verify_item_deltas",
        "read_audit_log",
        "verify_audit_log",
    ),
    "bear.evolution": ("Evolution",),
    "bear.synthesis": ("EvolutionConfig",),
    "bear.genetics.breeding": (
        "breed",
        "BreedingConfig",
        "BreedResult",
    ),
    "bear.genetics.expression": ("express",),
    "bear.memory": (
        "ExperienceEvent",
        "MemoryExtractor",
        "LLMMemoryExtractor",
    ),
    "bear.item_digest": (
        "ItemDigest",
        "item_digest",
    ),
    "bear.items": (
        "ITEM_FACET",
        "ItemError",
        "carries",
        "classes_of",
        "effective_salience",
        "is_item",
        "item",
        "adjust",
        "reinforce",
        "set_importance",
        "respond",
    ),
    "bear.query_refiner": ("QueryRefiner",),
    "bear.twin": (
        "TwinBuilder",
        "ObservationKind",
    ),
    "bear.population": (
        "Population",
        "DiffusionStrategy",
        "DiffusionResult",
        "ExamResult",
        "AgentFitness",
        "extract_answer",
    ),
}
_EXPORTS = {name: module for module, names in _EXPORT_GROUPS.items() for name in names}
__all__ = list(_EXPORTS)


def __getattr__(name):
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module), name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))
