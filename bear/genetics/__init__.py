"""Genetics primitives, loaded independently of agent orchestration."""

from importlib import import_module

_EXPORT_GROUPS = {
    "bear.models": (
        "GeneLocus",
        "LocusRegistry",
        "Dominance",
        "CrossoverMethod",
    ),
    "bear.genetics.breeding": (
        "breed",
        "BreedingConfig",
        "BreedResult",
    ),
    "bear.genetics.expression": ("express",),
    "bear.evolution": ("Evolution",),
    "bear.synthesis": ("EvolutionConfig",),
    "bear.genetics.genotype": (
        "genes_to_corpus",
        "expressed_genes",
        "locus_registry",
        "breeding_config",
        "dominance_for_ploidy",
        "PLOIDY_DOMINANCE",
        "DEFAULT_LOCUS_KEY",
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
