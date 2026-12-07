"""Genetics REST API — exposes BEAR's genetics engine over HTTP.

This module wraps :func:`bear.evolution.breed` and :func:`bear.evolution.express`
so external clients (e.g. the NestJS ``bear-evolution-service`` web app) can use
BEAR's real diploid / Mendelian / dominance genetics without reimplementing it.

Design notes
------------
* **Embedding-free.** ``breed()`` and ``express()`` operate purely on corpus
  text + numeric dominance metadata, so this service needs no embedding model,
  no GPU, and no ML stack. Phenotype extraction (stats/appearance) is *not* done
  here — the web app keeps its own BM25 phenotype and feeds it the expressed
  genes returned by this API.
* **Genotype = Corpus.** A creature's genotype is a BEAR ``Corpus`` (one or two
  alleles per locus). It round-trips over the wire as a list of instruction
  dicts (``corpus`` field) and is the source of truth the client persists.
* **Breeding model is a parameter.** ``recombination`` x ``ploidy`` selects the
  genetics, mirroring the ecosystem example's ``world.recombination`` /
  ``world.ploidy`` knobs, so the client can compare models at runtime.
* **Divergence from the example (intentional):** the example's ``build_corpus``
  iterates ``BEHAVIOR_CATEGORIES`` (10 loci, *no* ``movement_style``), so it does
  not genetically recombine ``movement_style``. This service breeds all 11
  ``GENE_CATEGORIES`` loci for completeness.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, FastAPI, HTTPException
from pydantic import BaseModel, Field

from bear.corpus import Corpus
from bear.genetics import (
    PLOIDY_DOMINANCE,
    breed,
    breeding_config,
    dominance_for_ploidy,
    expressed_genes,
    genes_to_corpus,
    locus_registry,
)

# The 11 gene loci for this ecosystem (kept in sync with gene_engine.GENE_CATEGORIES).
# This is the only domain-specific bit here; all genetics logic is core (bear.genetics).
GENE_CATEGORIES: list[str] = [
    "personality",
    "social_style",
    "movement_style",
    "reaction_pattern",
    "mating",
    "foraging",
    "predator_defense",
    "climate_survival",
    "territorial",
    "stealth",
    "sensory",
]

Ploidy = Literal["haploid", "diploid_dominant", "diploid_codominant"]
Recombination = Literal["locus", "splice"]


def _registry(ploidy: str):
    """LocusRegistry over this ecosystem's loci at the given ploidy."""
    return locus_registry(GENE_CATEGORIES, dominance_for_ploidy(ploidy))


# Corpus <-> JSON serialization lives in the core (bear.corpus.Corpus.to_dicts /
# .from_dicts); genotype helpers live in bear.genetics — shared by every app.


# --------------------------------------------------------------------------
# Request / response models
# --------------------------------------------------------------------------
class BreedingModel(BaseModel):
    recombination: Recombination = "locus"
    ploidy: Ploidy = "haploid"


class Parent(BaseModel):
    """A parent genotype: give either a serialized ``corpus`` (preferred, keeps
    diploid state across generations) or a haploid ``genes`` dict (for founders)."""

    name: str = "parent"
    genes: dict[str, str] | None = None
    dominances: dict[str, float] | None = None
    corpus: list[dict[str, Any]] | None = None

    def to_corpus(self) -> Corpus:
        if self.corpus is not None:
            return Corpus.from_dicts(self.corpus)
        if self.genes is not None:
            return genes_to_corpus(self.name, self.genes, dominances=self.dominances)
        raise HTTPException(422, f"parent '{self.name}' needs either 'corpus' or 'genes'")


class BreedRequest(BaseModel):
    child_name: str
    seed: int = Field(..., description="Deterministic breeding seed (thread the client RNG here).")
    model: BreedingModel = BreedingModel()
    parent_a: Parent
    parent_b: Parent


class BreedResponse(BaseModel):
    child_name: str
    model: BreedingModel
    seed_used: int
    genes: dict[str, str]                       # expressed haploid-view phenotype
    corpus: list[dict[str, Any]]                # child genotype (source of truth)
    genotype: dict[str, list[str]]              # locus -> [allele_a_id, allele_b_id] (diploid only)
    locus_choices: dict[str, str]


class ExpressRequest(BaseModel):
    corpus: list[dict[str, Any]]
    ploidy: Ploidy = "haploid"


class ExpressResponse(BaseModel):
    genes: dict[str, str]


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------
router = APIRouter(prefix="/genetics", tags=["genetics"])


@router.post("/breed", response_model=BreedResponse)
def breed_endpoint(req: BreedRequest) -> BreedResponse:
    """Cross two parent genotypes using the selected breeding model."""
    ploidy = req.model.ploidy
    registry = _registry(ploidy)
    config = breeding_config(
        recombination=req.model.recombination, seed=req.seed, registry=registry,
    )

    result = breed(
        req.parent_a.to_corpus(),
        req.parent_b.to_corpus(),
        req.child_name,
        req.parent_a.name,
        req.parent_b.name,
        config=config,
        # Neutralise bear's recursive default persona template (avoids ~2^N
        # persona growth across generations); loci still segregate normally.
        custom_persona=req.child_name,
    )
    child = result.child
    return BreedResponse(
        child_name=req.child_name,
        model=req.model,
        seed_used=result.seed_used,
        genes=expressed_genes(child, registry),
        corpus=child.to_dicts(),
        genotype={k: list(v) for k, v in result.genotype.items()},
        locus_choices=result.locus_choices,
    )


@router.post("/express", response_model=ExpressResponse)
def express_endpoint(req: ExpressRequest) -> ExpressResponse:
    """Resolve a genotype corpus to its expressed phenotype genes."""
    return ExpressResponse(
        genes=expressed_genes(Corpus.from_dicts(req.corpus), _registry(req.ploidy))
    )


@router.get("/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "loci": GENE_CATEGORIES, "ploidy": list(PLOIDY_DOMINANCE)}


def create_app() -> FastAPI:
    """Standalone app so the service can run on its own port:

        uvicorn examples.evolutionary_ecosystem.server.genetics_api:create_app --factory
    """
    app = FastAPI(title="BEAR Genetics API", version="0.1.0")
    app.include_router(router)
    return app
