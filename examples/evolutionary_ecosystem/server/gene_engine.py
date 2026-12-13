"""Merged Gene Engine for Evolutionary Ecosystem.

Combines creature ecosystem's NPC gene categories (personality, social_style,
movement_style, reaction_pattern) with spatial evolution's survival categories
(foraging, predator_defense, climate_survival, territorial).

Provides:
- AppearanceParams + extract_appearance() for 3D rendering
- SkillSet + extract_skills() for movement abilities
- EntityStats + extract_stats() for survival stats
- BehaviorProfile + compute_behavior_profile() for BEAR-driven decisions
- Async breeding pipeline with LLM blending, point mutation, and spontaneous mutation
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import random
import re
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

import numpy as np

os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
os.environ.setdefault("TQDM_DISABLE", "1")
os.environ.setdefault("HF_HUB_OFFLINE", "1")

for _ln in ("model2vec", "sentence_transformers", "safetensors", "httpx"):
    logging.getLogger(_ln).setLevel(logging.ERROR)
logging.getLogger("httpx").setLevel(logging.WARNING)

import sys
_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE.parent.parent.parent))

from bear import (
    Config,
    Corpus,
    EmbeddingBackend,
    Instruction,
    InstructionType,
    ScopeCondition,
    PinnedText,
    repair_actions,
)
from bear.evolution import BreedingConfig, breed, express
from bear.llm import LLM
from bear.models import Context, CrossoverMethod, Dominance, GeneLocus, LocusRegistry
from bear.retriever import Embedder, Retriever
from bear.marker_code import (
    CachedInterpreter,
    EmbeddingInterpreter,
    EntailmentInterpreter,
    LLMInterpreter,
    MarkerCode,
    MarkerInterpretation,
    MarkerInterpreter,
    cross_encoder_nli,
    place_markers,
)
from bear.checks import conditions
from bear.markers import parse_actions, strip_actions

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# 8 gene categories (union of creature + spatial)
# ---------------------------------------------------------------------------

GENE_CATEGORIES = [
    # NPC genes (from creature ecosystem)
    "personality",
    "social_style",
    "movement_style",
    "reaction_pattern",
    "mating",
    # Survival genes (from spatial evolution)
    "foraging",
    "predator_defense",
    "climate_survival",
    "territorial",
    "stealth",
    "sensory",
]

_CATEGORY_DESCRIPTIONS = {
    "personality":      "the NPC's general disposition and inner character — curious, shy, bold, impulsive, gentle",
    "social_style":     "how the NPC interacts with others — friendly, aloof, protective, playful, competitive",
    "mating":           "level of interest in reproducing — very eager, eager, moderate, low, or rarely interested",
    "movement_style":   "preferred locomotion and movement quirks — rolling, bouncing, sneaking, sprinting in circles",
    "reaction_pattern": "how the NPC responds to stimuli — investigates, flees, ignores, approaches cautiously",
    "foraging":         "how the lifeform finds, identifies, and acquires food",
    "predator_defense": "how it detects, evades, or fights off predators",
    "climate_survival": "how it copes with harsh weather, floods, drought, and temperature extremes",
    "territorial":      "how it claims, defends, and expands its territory and resources",
    "stealth":          "how well the lifeform conceals itself — camouflage, silent movement, scent masking",
    "sensory":          "acuity of the lifeform's senses — how far and how early it detects predators, food, and other creatures",
}

# Which gene categories feed into the BEAR behavior corpus
BEHAVIOR_CATEGORIES = ["personality", "social_style", "mating", "reaction_pattern",
                       "foraging", "predator_defense", "climate_survival", "territorial",
                       "stealth", "sensory"]

# Priority tiers: survival-critical > environmental > lifestyle
_CATEGORY_PRIORITY = {
    "personality": 40, "social_style": 40, "mating": 70, "reaction_pattern": 40,
    "foraging": 60, "predator_defense": 80, "climate_survival": 60,
    "territorial": 60, "stealth": 80, "sensory": 80,
}
# Which feed into appearance
APPEARANCE_CATEGORIES = ["personality", "social_style", "reaction_pattern", "movement_style"]
MOVEMENT_CATEGORY = "movement_style"

# ---------------------------------------------------------------------------
# Behavior corpus scope tags
# ---------------------------------------------------------------------------

GENE_SCOPE_TAGS: dict[str, list[str]] = {
    "personality":      ["idle", "wander", "mood", "general"],
    "social_style":     ["nearby", "social", "other"],
    "mating":           ["breed", "mate", "reproduce"],
    "reaction_pattern": ["stimulus", "idle", "nearby", "mood"],
    "foraging":         ["food", "hunger", "foraging", "survival"],
    "predator_defense": ["predator", "threat", "defense", "danger"],
    "climate_survival": ["weather", "climate", "survival", "harsh"],
    "territorial":      ["territory", "intruder", "combat", "space"],
    "stealth":          ["stealth", "hide", "camouflage", "predator"],
    "sensory":          ["sense", "detect", "awareness", "predator", "danger"],
}

# ---------------------------------------------------------------------------
# Appearance extraction
# ---------------------------------------------------------------------------

APPEARANCE_PROBES = {
    "body_radius":  "large round plump stocky body with wide girth",
    "head_scale":   "large expressive oversized head with big features",
    "limb_length":  "long slender legs built for running, extended limbs",
    "tail_length":  "long prominent tail, dramatic sweeping tail display",
    "ear_pointy":   "sharp pointed upright ears, alert triangular ears",
}

PERSONALITY_COLOR_PROBES: dict[float, str] = {
    0.0:   "aggressive dominant fierce bold confrontational fighter",
    30.0:  "energetic impulsive excitable adventurous reckless daring",
    60.0:  "friendly warm cheerful outgoing generous welcoming social",
    100.0: "playful curious explorative inventive creative investigative",
    140.0: "gentle calm nurturing patient kind empathetic caring",
    180.0: "thoughtful analytical careful precise observant methodical",
    220.0: "shy reserved timid introverted quiet hesitant cautious",
    260.0: "aloof independent proud self-reliant distant solitary",
    300.0: "moody complex unpredictable brooding mysterious temperamental",
    330.0: "competitive protective territorial possessive assertive jealous",
}

SOCIAL_COLOR_PROBES: dict[float, str] = {
    0.0:   "hostile confrontational unfriendly rude aggressive",
    60.0:  "friendly cooperative sociable welcoming warm",
    120.0: "nurturing protective supportive collaborative",
    180.0: "neutral calm distant reserved professional",
    240.0: "shy withdrawn aloof introverted private",
    300.0: "playful charismatic flirtatious whimsical teasing",
}

REACTION_COLOR_PROBES: dict[float, str] = {
    0.0:   "aggressive bold reactive charges attacks confronts",
    40.0:  "cautious wary defensive tense alert watchful",
    80.0:  "curious investigative explorative approaches examines",
    140.0: "calm gentle careful methodical deliberate slow",
    200.0: "flighty nervous skittish startled retreats flees",
    260.0: "ignores passive neutral unresponsive indifferent",
    300.0: "playful excitable chases reactive bouncy energetic",
    340.0: "social friendly greets embraces welcoming warm",
}

MOVEMENT_COLOR_PROBES: dict[float, str] = {
    0.0:   "fast sprinting charging explosive powerful dash",
    50.0:  "bouncy hopping springy energetic leaping",
    100.0: "rolling tumbling spinning rotating",
    160.0: "steady walking even-paced deliberate plodding",
    220.0: "sneaking creeping stealthy silent tiptoeing",
    280.0: "circling spiraling looping orbital",
    330.0: "floating drifting gliding smooth flowing",
}

_APPEARANCE_RANGES = {
    "body_radius": (0.15, 0.50),
    "head_scale":  (0.60, 1.50),
    "limb_length": (0.20, 0.90),
    "tail_length": (0.10, 0.80),
    "ear_pointy":  (0.00, 1.00),
}


def _cosine_sim(a: np.ndarray, b: np.ndarray) -> float:
    na, nb = np.linalg.norm(a), np.linalg.norm(b)
    if na == 0 or nb == 0:
        return 0.0
    return float(np.dot(a, b) / (na * nb))


@dataclass
class AppearanceParams:
    body_radius:   float = 0.30
    head_scale:    float = 1.00
    limb_length:   float = 0.50
    tail_length:   float = 0.40
    ear_pointy:    float = 0.50
    primary_hue:   float = 0.0
    secondary_hue: float = 180.0
    tail_hue:      float = 90.0
    limb_hue:      float = 270.0

    def to_dict(self) -> dict[str, float]:
        return asdict(self)

    @classmethod
    def lerp_shape(cls, a: "AppearanceParams", b: "AppearanceParams", t: float = 0.5) -> "AppearanceParams":
        def _l(x: float, y: float) -> float:
            return x + (y - x) * t
        return cls(
            body_radius   = _l(a.body_radius, b.body_radius),
            head_scale    = _l(a.head_scale,  b.head_scale),
            limb_length   = _l(a.limb_length, b.limb_length),
            tail_length   = _l(a.tail_length, b.tail_length),
            ear_pointy    = _l(a.ear_pointy,  b.ear_pointy),
        )


def _extract_hue(text: str, probes: dict[float, str], embedder: Embedder) -> float:
    text_vec = embedder.embed_single(text)
    best_hue, best_sim = 0.0, -1.0
    for hue, probe in probes.items():
        probe_vec = embedder.embed_single(probe)
        sim = _cosine_sim(text_vec, probe_vec)
        if sim > best_sim:
            best_sim = sim
            best_hue = hue
    return best_hue


def extract_appearance(genes: dict[str, str], embedder: Embedder) -> AppearanceParams:
    """Extract numeric appearance params from genes."""
    personality  = genes.get("personality", "")
    social_style = genes.get("social_style", "")
    reaction     = genes.get("reaction_pattern", "")
    movement     = genes.get("movement_style", "")

    # Use personality + reaction for body shape estimation
    shape_text = " ".join(filter(None, [personality, reaction]))
    params: dict[str, float] = {}

    if shape_text:
        shape_vec = embedder.embed_single(shape_text)
        for param, probe_text in APPEARANCE_PROBES.items():
            probe_vec = embedder.embed_single(probe_text)
            raw = _cosine_sim(shape_vec, probe_vec)
            normalized = max(0.0, min(1.0, (raw - 0.40) / 0.35))
            lo, hi = _APPEARANCE_RANGES[param]
            params[param] = lo + normalized * (hi - lo)
    else:
        for param, (lo, hi) in _APPEARANCE_RANGES.items():
            params[param] = (lo + hi) / 2.0

    primary_hue   = _extract_hue(personality,  PERSONALITY_COLOR_PROBES, embedder) if personality  else 60.0
    secondary_hue = _extract_hue(social_style, SOCIAL_COLOR_PROBES,      embedder) if social_style else (primary_hue + 150) % 360
    tail_hue      = _extract_hue(reaction,     REACTION_COLOR_PROBES,    embedder) if reaction     else 90.0
    limb_hue      = _extract_hue(movement,     MOVEMENT_COLOR_PROBES,    embedder) if movement     else 270.0

    return AppearanceParams(
        body_radius   = params.get("body_radius",  0.30),
        head_scale    = params.get("head_scale",   1.00),
        limb_length   = params.get("limb_length",  0.50),
        tail_length   = params.get("tail_length",  0.40),
        ear_pointy    = params.get("ear_pointy",   0.50),
        primary_hue   = primary_hue,
        secondary_hue = secondary_hue,
        tail_hue      = tail_hue,
        limb_hue      = limb_hue,
    )


# ---------------------------------------------------------------------------
# Skill extraction
# ---------------------------------------------------------------------------

SKILL_PROBES = {
    "can_roll":     "tumbles rolls spins rotates body along ground",
    "tight_circle": "runs in tight circles circular spiral patterns",
    "bounce_gait":  "bouncy springy energetic hopping movement",
    "can_sneak":    "slow quiet stealthy creeping cautious movement",
    "speed":        "fast agile sprint rapid movement quick",
}

_SKILL_THRESHOLD = 0.60


@dataclass
class SkillSet:
    can_roll:     bool  = False
    tight_circle: bool  = False
    bounce_gait:  bool  = False
    can_sneak:    bool  = False
    speed_base:   float = 1.0

    def to_dict(self) -> dict:
        return asdict(self)


def extract_skills(genes: dict[str, str], embedder: Embedder) -> SkillSet:
    movement = genes.get("movement_style", "")
    if not movement:
        return SkillSet()

    move_vec = embedder.embed_single(movement)
    scores: dict[str, float] = {}
    for skill, probe_text in SKILL_PROBES.items():
        probe_vec = embedder.embed_single(probe_text)
        raw = _cosine_sim(move_vec, probe_vec)
        scores[skill] = max(0.0, min(1.0, (raw - 0.30) / 0.50))

    speed_score = scores.get("speed", 0.5)
    speed_base  = 0.5 + speed_score * 1.5

    return SkillSet(
        can_roll     = scores.get("can_roll",     0.0) > _SKILL_THRESHOLD,
        tight_circle = scores.get("tight_circle", 0.0) > _SKILL_THRESHOLD,
        bounce_gait  = scores.get("bounce_gait",  0.0) > _SKILL_THRESHOLD,
        can_sneak    = scores.get("can_sneak",     0.0) > _SKILL_THRESHOLD,
        speed_base   = round(speed_base, 2),
    )


# ---------------------------------------------------------------------------
# EntityStats extraction (from spatial evolution)
# ---------------------------------------------------------------------------

STAT_PROBES = {
    "speed": "Moves with exceptional speed and agility across terrain",
    "damage": "Delivers devastating attacks that cause severe injury",
    "defense": "Withstands physical attacks with tough hide and endurance",
    "attractiveness": "Displays vibrant signals of genetic fitness and beauty",
    "breed_drive": "Strongly motivated to find mates and reproduce frequently",
    "food_finding": "Expert at locating, tracking, and harvesting food efficiently",
    "climate_resist": "Survives extreme temperatures, storms, and harsh conditions",
    "aggression": "Initiates confrontation, fights rivals, attacks on sight",
    "sociability": "Cooperates, forms alliances, shares resources with others",
    "exploration_drive": "Compelled to scout unknown territory and discover new areas",
}


@dataclass
class EntityStats:
    speed: float = 0.5
    damage: float = 0.3
    defense: float = 0.3
    attractiveness: float = 0.3
    breed_drive: float = 0.3
    food_finding: float = 0.5
    climate_resist: float = 0.3
    aggression: float = 0.3
    sociability: float = 0.3
    exploration_drive: float = 0.5

    def to_dict(self) -> dict[str, float]:
        return asdict(self)


def extract_stats(genes: dict[str, str], embedder: Embedder) -> EntityStats:
    """Convert text genes to numeric stats via embedding similarity."""
    if not genes:
        return EntityStats()

    gene_vecs = [embedder.embed_single(t) for t in genes.values()]
    probe_vecs = {
        name: embedder.embed_single(text)
        for name, text in STAT_PROBES.items()
    }

    stat_vals: dict[str, float] = {}
    for stat_name, probe_vec in probe_vecs.items():
        sims = [_cosine_sim(gv, probe_vec) for gv in gene_vecs]
        raw = max(sims) if sims else 0.0
        normalized = (raw - 0.40) / 0.35
        stat_vals[stat_name] = max(0.05, min(1.0, normalized))

    return EntityStats(**stat_vals)


@dataclass(frozen=True)
class Physiology:
    """Physiology every creature shares when it is fixed rather than read from
    gene wording."""
    strengths:  dict[str, float]   # probe phrase -> strength
    stats:      EntityStats
    speed_base: float

    def to_dict(self) -> dict:
        return {"strengths": dict(self.strengths), "stats": self.stats.to_dict(),
                "speed_base": self.speed_base}


# ---------------------------------------------------------------------------
# Behavior profile (BEAR retrieval per situation)
# ---------------------------------------------------------------------------

@dataclass
class Situation:
    name: str
    query: str
    tags: list[str]
    primary_cat: str  # gene category that must match


# 25 situations — each maps to a primary gene category via required_tags.
# Multiple situations per category create a higher-dimensional behavior
# profile that resists cosine-similarity saturation in 9-dim space.
SITUATIONS: list[Situation] = [
    # --- foraging (3) ---
    Situation("food_seeking",
              "I'm hungry and need to find food to survive",
              ["food", "hunger", "foraging", "survival"],
              "foraging"),
    Situation("food_competition",
              "Another creature is heading for the same food I spotted",
              ["food", "competition", "foraging", "nearby"],
              "foraging"),
    Situation("food_scarcity",
              "Food is extremely scarce and I haven't eaten in a long time",
              ["food", "hunger", "survival", "starvation"],
              "foraging"),
    # --- predator_defense (3) ---
    Situation("combat",
              "Another creature is nearby and could be a threat",
              ["combat", "threat", "defense", "intruder"],
              "predator_defense"),
    Situation("group_defense",
              "A predator is attacking a nearby ally",
              ["combat", "social", "predator", "defense"],
              "predator_defense"),
    Situation("threat_assessment",
              "An unknown creature is approaching and I cannot tell if it is friendly",
              ["threat", "unknown", "caution", "defense"],
              "predator_defense"),
    # --- social_style (3) ---
    Situation("breeding",
              "A potential mate is nearby, should I reproduce",
              ["breed", "social", "nearby"],
              "social_style"),
    Situation("social",
              "A group of creatures is nearby",
              ["social", "nearby", "other"],
              "social_style"),
    Situation("cooperation",
              "Another creature is struggling with a task nearby and might need help",
              ["social", "cooperation", "nearby", "help"],
              "social_style"),
    Situation("herding",
              "A predator is nearby and I should group up with others for safety",
              ["predator", "social", "danger", "nearby"],
              "social_style"),
    # --- climate_survival (3) ---
    Situation("survival",
              "Weather is harsh and conditions are dangerous",
              ["weather", "climate", "survival", "harsh"],
              "climate_survival"),
    Situation("shelter_seeking",
              "A storm is approaching and I need to find shelter quickly",
              ["weather", "shelter", "survival", "storm"],
              "climate_survival"),
    Situation("heat_endurance",
              "The temperature is rising to extreme levels and becoming unbearable",
              ["weather", "heat", "survival", "climate"],
              "climate_survival"),
    # --- territorial (2) ---
    Situation("territory",
              "Something has entered my area",
              ["territory", "intruder", "combat", "space"],
              "territorial"),
    Situation("resource_guarding",
              "Another creature is approaching a resource I have been protecting",
              ["territory", "food", "guard", "defense"],
              "territorial"),
    # --- personality (3) ---
    Situation("exploration",
              "I'm wandering and discovering new things in unfamiliar territory",
              ["idle", "wander", "general"],
              "personality"),
    Situation("curiosity",
              "I see something unusual and glowing in the distance",
              ["explore", "curiosity", "unknown", "wander"],
              "personality"),
    Situation("rest_decision",
              "I have been active for a while and need to decide whether to keep going or rest",
              ["idle", "rest", "energy", "general"],
              "personality"),
    # --- stealth (2) ---
    Situation("stealth",
              "I need to hide and avoid being detected by a nearby predator",
              ["stealth", "hide", "camouflage", "predator"],
              "stealth"),
    Situation("ambush",
              "I want to approach prey without being noticed",
              ["stealth", "hunt", "camouflage", "food"],
              "stealth"),
    # --- sensory (2) ---
    Situation("detection",
              "I need to scan my surroundings for approaching threats or food sources",
              ["sense", "detect", "awareness", "predator", "danger"],
              "sensory"),
    Situation("tracking",
              "I found tracks or traces of another creature and need to follow them",
              ["sense", "track", "awareness", "hunt"],
              "sensory"),
    # --- movement_style (2) — previously unmapped ---
    Situation("navigation",
              "I need to move and walk across the ground to reach somewhere, choosing my pace and stride pattern",
              ["movement", "terrain", "travel", "navigate"],
              "movement_style"),
    Situation("pacing",
              "I am walking and moving around with no particular urgency, just covering ground at my natural pace",
              ["movement", "idle", "travel", "wander"],
              "movement_style"),
    # --- reaction_pattern (2) — previously unmapped ---
    Situation("surprise_reaction",
              "Something unexpected just happened and I need to react and respond immediately",
              ["surprise", "threat", "reaction", "startle"],
              "reaction_pattern"),
    Situation("noise_response",
              "A sudden stimulus demands my immediate response and first instinct reaction",
              ["sound", "alert", "reaction", "awareness"],
              "reaction_pattern"),
]

SITUATION_NAMES = [s.name for s in SITUATIONS]


@dataclass
class SituationResult:
    strength:      float
    gene_category: str
    gene_text:     str
    similarity:    float


class NullBehaviorProfile:
    """Uniform 0.3 profile used for BEAR-Off ablation condition.
    All situations return the same neutral score so tick() has no
    BEAR-driven guidance."""
    def strength(self, situation_name: str) -> float:
        return 0.3
    def to_dict(self) -> dict:
        return {}


@dataclass
class BehaviorProfile:
    situations: dict[str, SituationResult]

    def strength(self, situation_name: str) -> float:
        r = self.situations.get(situation_name)
        return r.strength if r else 0.3

    def to_dict(self) -> dict[str, dict[str, Any]]:
        return {
            name: {
                "strength":      round(r.strength, 3),
                "gene_category": r.gene_category,
                "gene_text":     r.gene_text[:80],
                "similarity":    round(r.similarity, 3),
            }
            for name, r in self.situations.items()
        }


def compute_behavior_profile(
    corpus: Corpus,
    config: Config,
    shared_embedder: "Embedder | None" = None,
) -> BehaviorProfile:
    """Run BEAR retrieval for each situation against the creature's corpus."""
    retriever = Retriever(corpus, config=config)
    if shared_embedder is not None:
        retriever._embedder = shared_embedder
    retriever.build_index()

    results: dict[str, SituationResult] = {}
    for sit in SITUATIONS:
        ctx = Context(tags=sit.tags + [f"cat:{sit.primary_cat}"])
        scored = retriever.retrieve(query=sit.query, context=ctx, top_k=3, threshold=0.3)
        if scored:
            top = scored[0]
            cat = top.instruction.metadata.get("gene_category", "unknown")
            results[sit.name] = SituationResult(
                strength      = top.final_score,
                gene_category = cat,
                gene_text     = top.instruction.content,
                similarity    = top.similarity,
            )
        else:
            results[sit.name] = SituationResult(
                strength=0.0, gene_category="none", gene_text="", similarity=0.0,
            )

    return BehaviorProfile(situations=results)


# ---------------------------------------------------------------------------
# Build BEAR corpus from all 8 gene categories
# ---------------------------------------------------------------------------

# (soft tags, content template) or, for a situation that must gate, a third
# element holding the required_tags. The gate tag is also a soft tag in all
# four gated entries, deliberately: ScopeCondition.matches reads the soft tags
# whenever any other condition is set, so an entry gated on a tag it does not
# also carry softly would be set aside by the threshold on a query unlike its
# own text, as the threshold has done to gated entries since a library fix.
# Nothing here passes gate_tags, so a gate that admits an entry puts its tag in
# Context.tags too and the soft branch matches. Keep that true when adding a gated situation.
_CORPUS_TEMPLATES: dict[
    str, list[tuple[list[str], str] | tuple[list[str], str, list[str]]]
] = {
    "personality": [
        (["idle", "wander", "general"],
         "Relaxed and alone — disposition: {gene_text} "
         "Use [!wander] to explore or [!approach(item=food)] if hungry. "
         "[!thought(just taking it easy)]"),
        (["mood_excited", "mood_happy", "general"],
         "Feeling excited — personality: {gene_text} "
         "Use [!sprint] or [!roll] to express this energy. [!mood(excited)]"),
        (["mood_cautious", "mood_annoyed", "stimulus"],
         "Uncomfortable or wary — reaction: {gene_text} "
         "Use [!sneak] and [!mood(cautious)] to stay alert."),
        (["skill_rolling", "idle", "general"],
         "Feeling playful and nimble — personality: {gene_text} "
         "Use [!roll] to tumble around. [!mood(playful)]"),
        (["skill_bounce", "mood_happy", "general"],
         "Bouncy and cheerful — personality: {gene_text} "
         "Use [!circle] to bounce in a happy pattern. [!mood(happy)]"),
    ],
    "social_style": [
        (["nearby", "social", "other"],
         "Another creature is close — social instinct: {gene_text} "
         "Use [!approach(nearest)] to interact or [!wander] to keep distance."),
        (["greeting", "social"],
         "First time meeting someone — social style: {gene_text} "
         "Use [!approach(nearest)] to greet them. [!mood(happy)] "
         "[!thought(hello there)]"),
        (["social", "mood_playful"],
         "A playful social moment — style: {gene_text} "
         "Use [!approach(nearest)] and [!mood(playful)] to play together. [!roll]"),
    ],
    "mating": [
        (["breed"],
         "{gene_text}",
         ["breed"]),
    ],
    "reaction_pattern": [
        (["stimulus", "idle", "nearby"],
         "Something caught attention — reaction: {gene_text} "
         "Use [!approach(nearest)] to investigate or [!sneak] to observe cautiously. "
         "[!thought(what is that)]"),
        (["idle", "wander"],
         "No stimulus — default pattern: {gene_text} "
         "Use [!wander] to move around the environment."),
        (["mood_cautious", "stimulus"],
         "Uncertain stimulus — response: {gene_text} "
         "Use [!sneak] and [!mood(cautious)] to assess carefully."),
    ],
    "foraging": [
        (["food", "hunger", "survival"],
         "Hungry — foraging strategy: {gene_text} "
         "Use [!approach(item=food)] to find food. [!mood(cautious)] "
         "[!thought(need to eat)]"),
        (["food", "foraging", "idle"],
         "Could gather food — foraging instinct: {gene_text} "
         "Use [!approach(item=food)] to seek food or [!wander] to forage."),
        (["food_nearby", "hunger"],
         "Food spotted while hungry — foraging drive: {gene_text} "
         "Use [!approach(item=food)] [!sprint] to grab it quickly."),
        (["survival", "hunger", "harsh"],
         "Survival critical — foraging: {gene_text} "
         "Use [!approach(item=food)] [!sprint] to find food urgently. "
         "[!thought(starving)]"),
    ],
    # Gated on the predator's situation (brain.build_context), far then near.
    # Up to 0.6.1 the gates were "flee" and "rally" (see situation_tags).
    "predator_defense": [
        (["predator", "danger", "predator_far"],
         "Predator detected — defense strategy: {gene_text} "
         "React with [!flee] to escape. "
         "[!mood(cautious)] [!thought(run)]",
         ["predator_far"]),
        (["predator", "danger", "predator_near"],
         "Predator attack — strength in numbers: {gene_text} "
         "Use [!approach(nearest)] to group up, then [!rally] to fight back together. "
         "[!mood(excited)] [!thought(stand together)]",
         ["predator_near"]),
        (["defense", "survival", "danger"],
         "Need to protect self — defense instinct: {gene_text} "
         "Use [!flee] to escape danger or [!rally] to defend with nearby allies."),
    ],
    "climate_survival": [
        # Gated on the weather tag, as the mating template is on breed.
        (["weather", "climate", "survival"],
         "Weather is harsh — climate survival: {gene_text}",
         ["weather"]),
        (["harsh", "survival", "climate"],
         "Extreme conditions — adaptation: {gene_text} "
         "[!mood(cautious)] [!thought(need cover)]"),
        (["weather", "idle"],
         "Weather awareness — climate instinct: {gene_text}"),
    ],
    "territorial": [
        (["enraged", "aggression", "nearby"],
         "Overcome with rage — territorial fury: {gene_text} "
         "Use [!challenge(nearest)] to confront the intruder. [!mood(annoyed)]"),
        (["territory", "idle"],
         "Surveying territory — behavior: {gene_text} "
         "Use [!wander] to patrol the area. [!mood(cautious)]"),
        (["combat", "nearby", "aggression"],
         "Rival nearby — territorial: {gene_text} "
         "Use [!challenge(nearest)] to confront or [!sneak] to withdraw."),
    ],
    "stealth": [
        (["stealth", "predator", "danger"],
         "Need to avoid detection — stealth capability: {gene_text} "
         "Use [!sneak] and [!mood(cautious)] to hide from threats."),
        (["stealth", "idle"],
         "Trying to remain unseen — concealment instinct: {gene_text} "
         "Use [!sneak] to stay hidden. [!thought(stay quiet)]"),
        (["skill_sneak", "predator", "danger"],
         "Predator nearby, must hide — stealth response: {gene_text} "
         "Use [!sneak] to avoid being detected. [!mood(cautious)]"),
    ],
    "sensory": [
        (["sense", "idle", "general"],
         "Scanning environment — senses: {gene_text} "
         "Use [!wander] to scan the area. [!mood(cautious)]"),
        (["sense", "predator", "danger"],
         "Watching for predators — detection: {gene_text} "
         "Use [!sneak] to stay alert or [!flee] if threat detected."),
        (["idle", "wander", "general"],
         "Environmental awareness — senses: {gene_text} "
         "Use [!wander] to explore and observe surroundings. "
         "[!thought(looking around)]"),
    ],
}


# The regular checks. A gene says which ones it answers with condition markers,
# [!on(hunger)] and so on, as a promoter says when a gene is switched on. A gene
# with no condition answers the general check. A condition is part of the allele's
# text, so it is inherited with it and can change under mutation.
CHECKS = ("danger", "weather", "hunger", "breeding")   # tie order; "general" when none fires

# The regulation founders start with, by locus: the check and the sentence that
# says it. Unlisted loci start unregulated.
FOUNDER_CONDITIONS: dict[str, tuple[str, str]] = {
    "predator_defense": ("danger", "It acts on this when a predator appears"),
    "stealth":          ("danger", "It acts on this when a predator appears"),
    "climate_survival": ("weather", "It acts on this when the weather turns harsh"),
    "foraging":         ("hunger", "It acts on this when hungry"),
    "mating":           ("breeding", "It acts on this when a partner is ready to mate"),
}
# Up to 0.6.1 the two predator loci said "near", which since 0.6.2 is one of the
# predator's two situations. --predator-situation 0.6.1 keeps these.
FOUNDER_CONDITIONS_0_6_1: dict[str, tuple[str, str]] = {
    "predator_defense": ("danger", "It acts on this when a predator is near"),
    "stealth":          ("danger", "It acts on this when a predator is near"),
}

# The territorial gene's rage template answers only rabies, which is a disease
# outside the checks.
_RAGE_TEMPLATE = ("territorial", 0)


def gene_conditions(text: str) -> list[str]:
    """The checks a gene's condition markers name, in order, each once."""
    return conditions(text, CHECKS)


def with_founder_condition(category: str, text: str) -> str:
    """``text`` with its locus's founder condition added as a sentence, unless the
    locus is unregulated or the allele already carries a condition.

    Applied at founding only. A corpus built later keeps whatever its alleles
    carry, so a lineage that loses its condition stays without it.
    """
    entry = FOUNDER_CONDITIONS.get(category)
    if PREDATOR_SITUATION == "0.6.1":
        entry = FOUNDER_CONDITIONS_0_6_1.get(category, entry)
    if not text or entry is None or gene_conditions(text):
        return text
    check, clause = entry
    return f"{text.rstrip()} {clause} [!on({check})]."


def _rage_flag(category: str, index: int) -> dict[str, bool]:
    return {"rage": True} if (category, index) == _RAGE_TEMPLATE else {}


def build_corpus(
    name: str,
    genes: dict[str, str],
    dominances: dict[str, float] | None = None,
) -> Corpus:
    """Build BEAR Corpus with situational instructions per gene category.

    *dominances* maps gene category -> per-allele dominance score; used by
    ``express()`` for DOMINANT loci to decide which allele wins in a
    heterozygote pairing. Default 1.0 if absent.
    """
    corpus = Corpus()
    for cat in BEHAVIOR_CATEGORIES:
        text = genes.get(cat)
        if not text:
            continue
        templates = _CORPUS_TEMPLATES.get(cat, [])
        score = (dominances or {}).get(cat, 1.0)
        for idx, entry in enumerate(templates):
            scope_tags = situation_tags(entry[0])
            content_template = entry[1]
            req_tags = situation_tags(entry[2]) if len(entry) > 2 else []
            prompt = content_template.format(gene_text=text)
            corpus.add(Instruction(
                id       = f"{name}-{cat}-{idx}",
                type     = InstructionType.DIRECTIVE,
                priority = _CATEGORY_PRIORITY.get(cat, 60),
                content  = text,
                scope    = ScopeCondition(tags=scope_tags, required_tags=req_tags),
                tags     = ([name] if NAMES_IN_MATCH else []) + [cat, f"cat:{cat}"] + scope_tags,
                metadata = {"gene_category": cat, "situation_idx": idx,
                            **_rage_flag(cat, idx),
                            "prompt": prompt, "dominance": score},
            ))
    return corpus


def random_founder_dominances(
    rng: random.Random,
    categories: list[str] | None = None,
) -> dict[str, float]:
    """Per-category Uniform(0,1) dominance scores for a founder NPC."""
    cats = categories if categories is not None else GENE_CATEGORIES
    return {cat: rng.random() for cat in cats}


def build_diploid_corpus(
    name: str,
    genes_a: dict[str, str],
    genes_b: dict[str, str],
    dominances_a: dict[str, float] | None = None,
    dominances_b: dict[str, float] | None = None,
) -> Corpus:
    """A corpus with two alleles at every locus, labeled ``a`` and ``b`` as
    breeding labels a child's, so meiosis treats it like any diploid."""
    corpus = Corpus()
    for label, genes, doms in (("a", genes_a, dominances_a), ("b", genes_b, dominances_b)):
        for inst in build_corpus(name, genes, dominances=doms):
            corpus.add(inst.model_copy(update={
                "id": f"{inst.id}-allele-{label}",
                "metadata": {**inst.metadata, "allele": label},
            }))
    return corpus


def founder_genome(
    name: str,
    genes: dict[str, str],
    rng: random.Random,
    *,
    ploidy: str = "haploid",
    genes_b: dict[str, str] | None = None,
) -> tuple[Corpus, dict[str, str]]:
    """A founder's corpus and the genes it expresses.

    A haploid founder carries ``genes``, one allele per locus, built from the
    same draws as before. A diploid founder also carries ``genes_b``, a second
    allele per locus drawn independently, and a dominance score for each, and
    expresses the dominant allele as a child does.
    """
    dominances = random_founder_dominances(rng)
    if ploidy == "haploid" or genes_b is None:
        return build_corpus(name, genes, dominances=dominances), genes
    dominances_b = random_founder_dominances(rng)
    corpus = build_diploid_corpus(name, genes, genes_b, dominances, dominances_b)
    expressed = _extract_genes_dict(corpus, True, _make_locus_registry(ploidy))
    for cat in GENE_CATEGORIES:
        expressed.setdefault(cat, genes.get(cat) or genes_b.get(cat) or "")
    return corpus, expressed


def random_mutation_dominance(
    rng: random.Random,
    *,
    alpha: float = 1.0,
    beta: float = 4.0,
) -> float:
    """Beta(α, β) draw for new mutations. Default biases recessive (mean ~0.2)."""
    return rng.betavariate(alpha, beta)


def random_spontaneous_dominance(rng: random.Random) -> float:
    """Beta(1, 6) draw for spontaneously-generated alleles — strongly recessive-biased (mean ~0.14)."""
    return rng.betavariate(1.0, 6.0)


# ---------------------------------------------------------------------------
# LLM prompts
# ---------------------------------------------------------------------------

# Nucleus and top-k sampling for every model call in this module: founders,
# names, blends, mutations and spontaneous alleles. Empty, the calls send
# neither, and a local server applies its model card's defaults, which no log
# records. Each call keeps its own temperature.
REWRITE_SAMPLING: dict = {}


def configure_rewrite_sampling(top_p: float | None = None, top_k: int | None = None) -> None:
    """Set the sampling the gene engine's model calls send. Call once at startup.

    ``None`` leaves a parameter to the server. The default sends neither, as runs
    did before the sampling could be set.
    """
    global REWRITE_SAMPLING
    if top_p is not None and not 0.0 < top_p <= 1.0:
        raise ValueError(f"top_p must be in (0, 1], got {top_p}")
    if top_k is not None and top_k < 1:
        raise ValueError(f"top_k must be at least 1, got {top_k}")
    REWRITE_SAMPLING = {name: value for name, value in
                        (("top_p", top_p), ("top_k", top_k)) if value is not None}


_SYSTEM = (
    "You design behavioral traits and survival strategies for whimsical NPCs in a "
    "creature evolution simulation. Be creative, specific, and varied."
)

# The action markers this simulation can actually execute — the same vocabulary
# brain.py offers the in-loop model. Genetic operators are screened against it so
# a paraphrase can never mint a marker with no handler behind it.
ACTION_VOCABULARY = [
    "[!approach(nearest|item=food|item=ball|item=flower|item=tree)]",
    "[!wander]", "[!roll]", "[!circle]", "[!sneak]", "[!sprint]",
    "[!mood(happy|playful|cautious|excited|annoyed)]",
    "[!effect(hearts|sparkles|exclamation|question_mark)]",
    "[!flee]", "[!hide]", "[!freeze]", "[!rally]", "[!challenge(nearest)]",
    "[!breed(nearest|high|medium|low)]", "[!thought]",
    "[!on(danger|weather|hunger|breeding)]",
]

# How mutation, blending and synthesis treat action markers. See
# design/marker-expression.md.
#   conserve   pin and repair. Markers survive every rewrite. The default.
#   interpret  strip, rewrite, then express markers from what the new text means.
#   free       unprotected paraphrase, the ablation arm. Every result published
#              before pin and repair was produced this way. BEAR_PRESERVE_MARKERS=0
#              also selects it.
MARKER_MODES = ("conserve", "interpret", "free")


def resolve_marker_mode(environ) -> str:
    """Read the marker mode from an environment mapping."""
    mode = (environ.get("BEAR_MARKER_MODE") or "").strip().lower()
    if not mode:
        preserve = environ.get("BEAR_PRESERVE_MARKERS", "1") not in ("0", "false", "False")
        mode = "conserve" if preserve else "free"
    if mode not in MARKER_MODES:
        raise ValueError(f"BEAR_MARKER_MODE must be one of {MARKER_MODES}, got {mode!r}")
    return mode


MARKER_MODE = resolve_marker_mode(os.environ)
PRESERVE_MARKERS = MARKER_MODE != "free"

# The code interpret mode expresses from: a lookup table keyed to what each
# marker does in this simulation (markers_to_decision and apply_decision in
# brain.py, the challenge queue in sim.py), not to what the word suggests. The
# meanings are written in the gene bank's own subjectless style, so that an
# inference model compares like with like. The includes and excludes are read by
# the LLM interpreter only. [!thought(...)] and [!effect(...)] are left out
# because they carry free text or decoration rather than behavior, and
# [!mood(...)] because it has no effect: the simulation recomputes every
# creature's mood from its happiness on every tick.
#
# The boundary that matters most: [!challenge(nearest)] attacks the nearest other
# creature, and the defenders around it can turn on the attacker. Fighting a
# predator is [!rally]. The gene bank's authors sometimes used challenge for
# fighting predators, which in this simulation makes a creature attack its kin.
ECOSYSTEM_MARKER_CODE = MarkerCode.from_dict({
    # Flee and rally are responses to danger. A predator is the only danger in
    # this simulation, and both act only while one is near.
    "[!flee]": {
        "meaning": "Runs away from a danger, such as a predator.",
        "includes": ["running from a predator", "escaping a threat to safety",
                     "bolting at the first sign of danger", "outrunning a hunter"],
        "excludes": ["shying away from something new or harmless, with no danger",
                     "avoiding rivals or intruders of its own kind",
                     "freezing or playing dead, which is [!freeze]", "hiding or keeping still",
                     "standing its ground or fighting back"],
    },
    "[!hide]": {
        "meaning": "Gets behind a boulder, out of the predator's sight.",
        "includes": ["hiding behind rocks or cover", "keeping out of sight until a predator passes",
                     "freezing behind cover"],
        "excludes": ["running away, which is [!flee]",
                     "moving quietly without stopping, which is [!sneak]",
                     "keeping still in the open, which is [!freeze]"],
    },
    "[!freeze]": {
        "meaning": "Stops moving and keeps still until danger passes.",
        "includes": ["freezing in place", "playing dead",
                     "keeping absolutely still when threatened"],
        "excludes": ["hiding behind rocks or cover, which is [!hide]",
                     "moving quietly, which is [!sneak]",
                     "running away, which is [!flee]"],
    },
    "[!rally]": {
        "meaning": "Gathers nearby kin to face a danger, such as a predator, together.",
        "includes": ["standing its ground against a predator", "fighting back against a predator",
                     "shielding the group from a predator's attack",
                     "gathering others to drive a threat off"],
        "excludes": ["boldness or confidence in general, with no danger present",
                     "confronting something new or harmless",
                     "defending territory against others of its own kind",
                     "grouping up for warmth or company, which is [!approach(nearest)]",
                     "attacking a member of its own kind", "running away alone"],
    },
    "[!challenge(nearest)]": {
        "meaning": "Attacks the nearest other creature of its own kind.",
        "includes": ["attacking a rival", "fighting another creature over territory or food",
                     "picking fights with others"],
        "excludes": ["fighting off a predator, which is [!rally]",
                     "threat displays or intimidation without attacking",
                     "taking or stealing food without fighting"],
    },
    "[!sneak]": {
        "meaning": "Moves quietly and stays hidden.",
        "includes": ["moving silently", "creeping through cover", "staying out of sight while moving"],
        "excludes": ["moving loudly or openly",
                     "freezing in place without moving, which is [!freeze]"],
    },
    "[!sprint]": {
        "meaning": "Runs fast.",
        "includes": ["running at full speed", "dashing", "sudden bursts of speed"],
        "excludes": ["walking at a steady pace"],
    },
    "[!wander]": {
        "meaning": "Roams about with no particular goal.",
        "includes": ["exploring aimlessly", "drifting from place to place"],
        "excludes": ["heading for a particular place, creature or food"],
    },
    "[!roll]": {
        "meaning": "Rolls around on the ground.",
        "includes": ["rolling in the dirt or in debris", "tumbling about"],
    },
    "[!circle]": {
        "meaning": "Moves around in circles.",
        "includes": ["circling", "running in loops", "pacing in a ring"],
    },
    "[!approach(nearest)]": {
        "meaning": "Goes up to the nearest creature to greet or socialize.",
        "includes": ["greeting others", "seeking company", "approaching a potential mate",
                     "staying close to others", "huddling together with others for warmth"],
        "excludes": ["waiting for others to come to it", "avoiding others"],
    },
    "[!approach(item=food)]": {
        "meaning": "Goes to food and eats it.",
        "includes": ["foraging", "eating", "heading for food"],
    },
    "[!approach(item=tree)]": {
        "meaning": "Goes to a tree for shelter from weather, or for shade.",
        "includes": ["sheltering under a tree", "seeking shade", "seeking shelter from bad weather",
                     "finding a sheltered spot or windbreak"],
    },
    # Mating, with the strength of the urge in the marker. Each starts a mating, and
    # the level sets how readily the creature is ready to breed.
    "[!breed(nearest)]": {
        "meaning": "Courts and mates with the nearest partner.",
        "includes": ["courting or mating with a partner, with no level of interest stated"],
        "excludes": ["a stated level of interest, which is [!breed(high)], "
                     "[!breed(medium)] or [!breed(low)]",
                     "refusing to mate at all"],
    },
    "[!breed(high)]": {
        "meaning": "Mates at every chance, with a very strong urge to reproduce.",
        "includes": ["very eager to reproduce", "an intense urge to mate"],
        "excludes": ["a moderate interest in mating, which is [!breed(medium)]",
                     "little interest in mating, which is [!breed(low)]"],
    },
    "[!breed(medium)]": {
        "meaning": "Mates readily, with a moderate interest in reproducing.",
        "includes": ["eager or willing to reproduce", "moderate interest in reproducing"],
        "excludes": ["a very strong urge to mate, which is [!breed(high)]",
                     "little interest in mating, which is [!breed(low)]"],
    },
    "[!breed(low)]": {
        "meaning": "Mates only now and then, with little interest in reproducing.",
        "includes": ["low interest in reproducing", "rarely interested in reproducing",
                     "reluctant to mate, but mating sometimes"],
        "excludes": ["a strong or moderate interest in mating", "refusing to mate at all"],
    },
    # Conditions: when the gene acts, not what it does.
    "[!on(danger)]": {
        "meaning": "Acts this way when a predator is near or attacking.",
        "includes": ["when a predator attacks", "at the first sign of danger",
                     "when threatened by a hunter"],
        "excludes": ["fighting others of its own kind", "being wary in general with no threat present"],
    },
    "[!on(weather)]": {
        "meaning": "Acts this way when the weather turns harsh: storm, cold or heat.",
        "includes": ["in a storm", "when it is cold", "in the heat", "when the weather turns bad"],
        "excludes": ["in mild or pleasant weather"],
    },
    "[!on(hunger)]": {
        "meaning": "Acts this way when hungry or short of food.",
        "includes": ["when hungry", "when food is scarce", "when starving", "when energy runs low"],
        "excludes": ["eating for pleasure when already full"],
    },
    "[!on(breeding)]": {
        "meaning": "Acts this way when a partner is ready to mate.",
        "includes": ["when ready to mate", "when a mate is near"],
        "excludes": ["ordinary friendliness with no courtship",
                     "a desire or eagerness to mate, which is a [!breed] marker"],
    },
})



def marker_table_fingerprint() -> dict[str, Any]:
    """Which markers the table held, for a run's metadata: the signatures in order,
    and a SHA-256 of the whole table (meanings, includes and excludes).

    A later reader can then tell a marker that was absent from one that was tried.
    """
    entries = [
        {"signature": m.signature, "meaning": m.meaning,
         "includes": list(m.includes), "excludes": list(m.excludes)}
        for m in ECOSYSTEM_MARKER_CODE.meanings
    ]
    blob = json.dumps(entries, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return {"signatures": [e["signature"] for e in entries],
            "sha256": hashlib.sha256(blob).hexdigest()}


_MARKER_INTERPRETER: MarkerInterpreter | None = None
_PLACEMENT_EMBEDDER: Any = None


def configure_marker_placement(embedder: Any) -> None:
    """Install the embedder conserve mode places markers with. Call once at startup.

    Unconfigured, the default embedding model loads on first use.
    """
    global _PLACEMENT_EMBEDDER
    _PLACEMENT_EMBEDDER = embedder


def _placement_embedder() -> Any:
    global _PLACEMENT_EMBEDDER
    if _PLACEMENT_EMBEDDER is None:
        _PLACEMENT_EMBEDDER = Embedder(Config().embedding_model)
        logger.info("Conserve mode: loaded %s to place markers", Config().embedding_model)
    return _PLACEMENT_EMBEDDER


# How well each conserved marker fit the mutated text it was placed in, keyed by
# that text, until _record_mutation logs it. A marker always goes in, even when
# no clause still means it, so a low meaning score marks an allele whose words and
# action have come apart (design/marker-expression.md).
_PLACEMENTS: dict[str, list[dict[str, Any]]] = {}


def _place(op: str, category: str, prose: str, sources) -> str:
    """Conserve mode: the parents' markers, each at the clause of ``prose`` that fits it."""
    placed = place_markers(prose, sources, ECOSYSTEM_MARKER_CODE, _placement_embedder())
    logger.debug("%s/%s: placed %s", op, category,
                 [(m.signature, m.clause_index) for m in placed.inserted] or "no markers")
    if op == "mutate":
        _PLACEMENTS[placed.text] = [
            {"marker": m.signature, "fit": _round(m.score), "meaning": _round(m.meaning_score),
             "source": _round(m.source_score)}
            for m in placed.inserted
        ]
    return placed.text


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 4)


def configure_marker_interpreter(interpreter: MarkerInterpreter | None) -> None:
    """Install the interpreter interpret mode uses. Call once at startup."""
    global _MARKER_INTERPRETER
    _MARKER_INTERPRETER = interpreter


def build_marker_interpreter(embedder: Any, llm: Any, environ=None) -> MarkerInterpreter:
    """Build interpret mode's interpreter from environment settings.

    BEAR_MARKER_INTERPRETER is ``embedding`` (the default), ``entailment`` or ``llm``.
    BEAR_MARKER_RADIUS is the cosine radius. The embedding interpreter requires it,
    because the right value depends on the embedder. Calibrate it with
    ``analysis/calibrate_marker_code.py``.
    BEAR_MARKER_THRESHOLD is the entailment probability, 0.5 by default.
    BEAR_MARKER_NLI_MODEL names the cross-encoder, by default
    ``cross-encoder/nli-deberta-v3-xsmall``. It loads on first use, on the CPU.
    BEAR_MARKER_SCRAMBLE, set to an integer seed, shuffles the code. That is the
    scramble control.
    The LLM interpreter calls the model with thinking off and no reasoning
    fallback, so a reasoning model answers directly.

    The result is always cached, so each distinct text is interpreted once.
    """
    environ = os.environ if environ is None else environ
    code = ECOSYSTEM_MARKER_CODE
    seed = (environ.get("BEAR_MARKER_SCRAMBLE") or "").strip()
    if seed:
        code = code.shuffled(int(seed))
    kind = (environ.get("BEAR_MARKER_INTERPRETER") or "embedding").strip().lower()
    if kind == "embedding":
        radius = (environ.get("BEAR_MARKER_RADIUS") or "").strip()
        if not radius:
            raise RuntimeError(
                "BEAR_MARKER_RADIUS must be set for the embedding interpreter. "
                "Calibrate it with analysis/calibrate_marker_code.py."
            )
        inner = EmbeddingInterpreter(code, embedder, radius=float(radius))
    elif kind == "entailment":
        threshold = float((environ.get("BEAR_MARKER_THRESHOLD") or "0.5").strip())
        model = (environ.get("BEAR_MARKER_NLI_MODEL") or "cross-encoder/nli-deberta-v3-xsmall").strip()
        inner = EntailmentInterpreter(code, cross_encoder_nli(model), threshold=threshold)
    elif kind == "llm":
        inner = LLMInterpreter(code, llm, thinking=False, reasoning_fallback=False)
    else:
        raise ValueError(
            f"BEAR_MARKER_INTERPRETER must be 'embedding', 'entailment' or 'llm', got {kind!r}"
        )
    return CachedInterpreter(inner)


def _screen_synthesis(text: str, *, op: str = "synthesize", category: str = "?") -> str:
    """Hold novel gene text to the executable action vocabulary.

    Applied to the synthesis pathway, where there is no parent text to conserve.
    Markers outside :data:`ACTION_VOCABULARY` are stripped rather than the whole
    gene rejected, so a single bad tag costs a marker and not an allele.
    """
    if not PRESERVE_MARKERS:
        return text
    report = repair_actions(text, PinnedText(text="", units=()),
                            allowed_markers=ACTION_VOCABULARY)
    _log_retention(op, category, report)
    return report.text

_INIT_PROMPT = """\
Generate traits for a whimsical NPC creature — one trait per category.
Each trait should be a specific, vivid description in 1-3 sentences.
Different creatures should feel genuinely different from each other.

Categories:
{category_list}

Output a JSON object mapping category name to trait string.
Example: {{"personality": "...", "foraging": "...", ...}}

Output ONLY the JSON object, nothing else."""

_BLEND_PROMPT = """\
Two parent creatures are producing an offspring. Blend their {category} traits.

Parent A ({category}): "{content_a}"
Parent B ({category}): "{content_b}"

Generate one trait (1-3 sentences) combining elements from both parents.

Output ONLY the trait text, nothing else."""

_MUTATE_PROMPT = """\
A creature has this {category} trait:
"{content}"

Generate a mutated version — a plausible variation with a different twist.
Keep it to 1-3 sentences.

Output ONLY the trait text, nothing else."""

_SPONTANEOUS_PROMPT = """\
Generate a completely new {category} trait for an NPC creature.
Make it creative, unusual, and specific. Avoid generic descriptions.

Output ONLY the trait text, nothing else."""

_NAME_PROMPT = """\
Give this creature a cute, short single-word name that matches its personality.
Good examples: Wobble, Pip, Mochi, Biscuit, Zippy, Blaze, Wisp, Sage, Fang, Spark.

Personality: "{personality}"

Output ONLY the name, one word, nothing else."""

# ---------------------------------------------------------------------------
# Text cleaning helpers
# ---------------------------------------------------------------------------

_REASONING_PAT = re.compile(
    r"(?i)^(okay|let me|let's|first|hmm|so\b|the key|wait|ah|"
    r"i need|since|well|alright|now|right|maybe|perhaps|the user|"
    r"generate a|here is|here's|sure|of course|output|yes[,.]|"
    r"that's a|this is a|i'll|i will)"
)

_PROMPT_ECHO = re.compile(
    r"(?i)(output only|json object|example format|behavioral category|categories:)"
)


def _clean(text: str) -> str:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL)
    text = text.strip().strip('"').strip()
    if _REASONING_PAT.match(text):
        quoted = re.findall(r'"([^"]{20,})"', text)
        if quoted:
            text = quoted[0]
        else:
            paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
            short = [p for p in paragraphs if len(p) < 400]
            if short:
                text = short[-1]
        if _REASONING_PAT.match(text):
            return ""
    if len(text) > 400:
        sentences = re.split(r"(?<=[.!?])\s+", text)
        if len(sentences) > 3:
            text = " ".join(sentences[:3])
    return text.strip().strip('"').strip()


def _is_valid(text: str) -> bool:
    if len(text) < 10 or len(text) > 400:
        return False
    if _PROMPT_ECHO.search(text):
        return False
    if _REASONING_PAT.match(text):
        return False
    return True


def _parse_gene_dict(raw: str) -> dict[str, str]:
    text = raw.strip()
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if match:
        try:
            obj = json.loads(match.group())
            if isinstance(obj, dict):
                result: dict[str, str] = {}
                for cat in GENE_CATEGORIES:
                    val = obj.get(cat, "")
                    if isinstance(val, str) and _is_valid(val.strip()):
                        result[cat] = val.strip()
                return result
        except json.JSONDecodeError:
            pass
    return {}


_FALLBACK_GENES: dict[str, str] = {
    "personality":      "Curious and gentle, always looking around with wide eyes.",
    "social_style":     "Friendly to strangers, enjoys being in groups.",
    "movement_style":   "Walks at a steady pace, occasionally skipping.",
    "reaction_pattern": "Investigates new things slowly and carefully.",
    "foraging":         "Patiently searches the ground for food, sniffs the air for scents.",
    "predator_defense": "Freezes when sensing danger, then bolts for the nearest cover.",
    "climate_survival": "Huddles into a compact ball when weather turns harsh.",
    "territorial":      "Marks territory boundaries and patrols them regularly.",
    "stealth":          "Stays low and quiet when threatened, blending into surroundings as best it can.",
    "sensory":          "Average awareness of surroundings, notices obvious threats at moderate distance.",
    "mating":           "Moderate interest in reproducing [!approach(nearest)] [!breed(nearest)]",
}

# ---------------------------------------------------------------------------
# Async gene + name generation
# ---------------------------------------------------------------------------


_GENE_BANK: list[dict[str, str]] = []  # loaded lazily to avoid circular import

def _get_gene_bank() -> list[dict[str, str]]:
    """Load the gene bank lazily from the eval harness."""
    global _GENE_BANK
    if not _GENE_BANK:
        try:
            from examples.evolutionary_ecosystem.eval.harness import GENE_BANK
            _GENE_BANK = list(GENE_BANK)
            logger.info("Gene bank loaded: %d archetypes", len(_GENE_BANK))
        except Exception as e:
            logger.warning("Gene bank not available (%s) — will use LLM generation", e)
    return _GENE_BANK

# Mating genes to supplement the gene bank (which predates the mating category)
_MATING_GENES: list[str] = [
    "Very eager to reproduce [!approach(nearest)] [!breed(nearest)] [!mood(happy)]",
    "Eager to reproduce [!approach(nearest)] [!breed(nearest)] [!mood(happy)]",
    "Moderate interest in reproducing [!approach(nearest)] [!breed(nearest)]",
    "Low interest in reproducing [!approach(nearest)] [!breed(nearest)]",
    "Rarely interested in reproducing [!approach(nearest)]",
]


# Founder alleles consistent with the marker table. Interpret mode re-expresses
# markers only after a rewrite, so without this a founder keeps the markers its
# authors placed by hand, some of which contradict ECOSYSTEM_MARKER_CODE (the gene
# bank uses [!challenge(nearest)] for fighting predators, which here attacks kin).
# analysis/interpret_founders.py writes a file mapping every founder allele to its
# interpreted text. Once reviewed, BEAR_FOUNDER_ALLELES names it. Every marker mode
# then builds founders from it, so all arms start from the same alleles.
_FOUNDER_ALLELES: dict[str, str] = {}
_FOUNDER_SOURCE: dict[str, str] | None = None


def _marker_signatures(text: str) -> list[str]:
    return [text[s:e] for s, e in (m.span for m in parse_actions(text))]


def founder_allele_pool() -> list[dict[str, Any]]:
    """Every distinct allele a founder can be built from, with where each comes from."""
    pool: dict[str, dict[str, Any]] = {}

    def add(text: str, source: str, category: str) -> None:
        entry = pool.setdefault(text, {"text": text, "category": category, "sources": []})
        entry["sources"].append(source)

    for index, archetype in enumerate(_get_gene_bank()):
        for category, text in archetype.items():
            if category != "mating":  # founders take their mating gene from _MATING_GENES
                add(text, f"gene_bank[{index}]", category)
    for index, text in enumerate(_MATING_GENES):
        add(text, f"mating[{index}]", "mating")
    for category, text in _FALLBACK_GENES.items():
        add(text, f"fallback[{category}]", category)
    return list(pool.values())


def load_founder_alleles(path: str | Path) -> dict[str, str]:
    """Read a reviewed founder file, mapping each original allele to the text founders use.

    Raises ValueError if a replacement carries a marker outside the marker table, so
    a hand edit cannot slip in a marker the table does not define.
    """
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    allowed = set(ECOSYSTEM_MARKER_CODE.signatures)
    mapping: dict[str, str] = {}
    for row in data["alleles"]:
        replacement = row["interpreted"]
        unknown = sorted(set(_marker_signatures(replacement)) - allowed)
        if unknown:
            raise ValueError(f"founder allele carries markers outside the table: {unknown}")
        mapping[row["text"]] = replacement
    return mapping


def configure_founder_alleles(mapping: dict[str, str] | None, source: dict[str, str] | None = None) -> None:
    """Install founder replacements, or clear them with ``None``. Call once at startup.

    An allele missing from the mapping stays as written, with a warning.
    """
    global _FOUNDER_ALLELES, _FOUNDER_SOURCE
    _FOUNDER_ALLELES = dict(mapping or {})
    _FOUNDER_SOURCE = source if mapping else None
    if mapping:
        missing = [a for a in founder_allele_pool() if a["text"] not in _FOUNDER_ALLELES]
        if missing:
            logger.warning("%d founder alleles are not in the founder file and stay as written",
                           len(missing))


def configure_founders_from_env(environ=None) -> str | None:
    """Load the file BEAR_FOUNDER_ALLELES names, if it is set. Returns its path, or None."""
    environ = os.environ if environ is None else environ
    path = (environ.get("BEAR_FOUNDER_ALLELES") or "").strip()
    if not path:
        configure_founder_alleles(None)
        return None
    digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    configure_founder_alleles(load_founder_alleles(path), source={"path": path, "sha256": digest})
    return path


def founder_alleles_source() -> dict[str, str] | None:
    """The founder file in use, as ``{"path", "sha256"}``, for a run's metadata."""
    return _FOUNDER_SOURCE


def _founder(text: str, category: str) -> str:
    """The allele a founder carries: the founder file's version of ``text`` if
    there is one, with its locus's founder condition."""
    return with_founder_condition(category, _FOUNDER_ALLELES.get(text, text))


# How a founder draws its alleles from the gene bank.
#   locus      each locus from an archetype drawn for that locus alone, so the
#              loci start unlinked. The default.
#   archetype  every locus from one archetype, so a founder is one archetype and
#              its loci start fully linked.
# Either way the mating locus comes from the curated mating alleles.
FOUNDER_DRAWS = ("locus", "archetype")
FOUNDER_DRAW = "locus"


def configure_founder_draw(draw: str) -> None:
    """Set how founders draw their alleles. Call once at startup."""
    global FOUNDER_DRAW
    if draw not in FOUNDER_DRAWS:
        raise ValueError(f"the founder draw must be one of {FOUNDER_DRAWS}, got {draw!r}")
    FOUNDER_DRAW = draw


# Whether creatures' names enter the text their genes are retrieved by. On, a
# founder's genes are tagged with its name, a bred gene keeps its parent's name
# tag and gains the child's (BreedingConfig.name_tags), and a bred creature's
# index holds a persona entry whose text is its name. That was the behavior
# up to bear 0.5.0, and of the ALife paper's runs. A gene copy then carried the
# name of every creature it passed through, and the names changed 1.4% of
# predator decisions. Off, the default since 26 Nov 2026, no name is in any tag
# and there is no persona entry. Names stay in ids, where nothing embeds them.
NAMES_IN_MATCH = False


def configure_names_in_match(on: bool) -> None:
    """Set whether names enter the match. Call once at startup."""
    global NAMES_IN_MATCH
    NAMES_IN_MATCH = bool(on)


# Which retrieval the simulation's Config objects use. "current" is the
# library's own. "0.3" turns on every Config.restore_* switch that bear 0.4.0 to
# 0.4.2 added, which brings back bear 0.3's retrieval, the one the ALife paper's
# runs used. Those releases fixed how a search pools,
# orders and resolves its candidates. Here only a search with no gate changes, so
# the breed probe of physiology does, and with it fixed physiology's breed
# strength.
RETRIEVALS = ("current", "0.3")
RETRIEVAL_0_3 = {
    "restore_pool_by_k": True,
    "restore_ungated_pool": True,
    "restore_unchecked_requires": True,
    "restore_ranked_resolution": True,
    "restore_removed_acting": True,
    "restore_flat_backfill": True,
    "restore_dropped_rows": True,
    "restore_tie_order": True,
}
RETRIEVAL = "current"


def configure_retrieval(retrieval: str) -> None:
    """Set which retrieval later Config objects use. Call once at startup,
    before the simulation builds its Config."""
    global RETRIEVAL
    if retrieval not in RETRIEVALS:
        raise ValueError(f"the retrieval must be one of {RETRIEVALS}, got {retrieval!r}")
    RETRIEVAL = retrieval


def retrieval_settings() -> dict[str, bool]:
    """The Config switches the configured retrieval needs (none for current)."""
    return dict(RETRIEVAL_0_3) if RETRIEVAL == "0.3" else {}


# How the predator's two situations are described and gated. "current", the
# default since 0.6.2, says how far away the predator is (brain.PREDATOR_QUERIES)
# and gates the two predator_defense copies with predator_far and predator_near.
# "0.6.1" brings back the texts and the gate tags of 0.6.1 and earlier, which the
# ALife paper's runs used. Those tags were flee (far) and rally (near), which name
# actions, not situations. It also keeps the 0.6.1 founder sentence of the two
# predator loci, "when a predator is near" (FOUNDER_CONDITIONS_0_6_1).
PREDATOR_SITUATIONS = ("current", "0.6.1")
PREDATOR_TAGS_0_6_1 = {"predator_far": "flee", "predator_near": "rally"}
PREDATOR_SITUATION = "current"


def configure_predator_situation(mode: str) -> None:
    """Set how the predator's situations are described. Call once at startup,
    before any corpus is built."""
    global PREDATOR_SITUATION
    if mode not in PREDATOR_SITUATIONS:
        raise ValueError(f"the predator situation must be one of {PREDATOR_SITUATIONS}, "
                         f"got {mode!r}")
    PREDATOR_SITUATION = mode


def situation_tags(tags: list[str]) -> list[str]:
    """``tags`` as the configured predator situation names them."""
    if PREDATOR_SITUATION == "0.6.1":
        return [PREDATOR_TAGS_0_6_1.get(t, t) for t in tags]
    return list(tags)


async def generate_npc_genes(llm: LLM, rng: random.Random) -> dict[str, str]:
    """A founder's genes: from the gene bank, as FOUNDER_DRAW says, else via LLM."""
    gene_bank = _get_gene_bank()
    if gene_bank:
        base = rng.choice(gene_bank) if FOUNDER_DRAW == "archetype" else None
        result: dict[str, str] = {}
        for cat in GENE_CATEGORIES:
            if cat == "mating":
                result[cat] = _founder(rng.choice(_MATING_GENES), cat)
                continue
            source = base if base is not None else rng.choice(gene_bank)
            result[cat] = _founder(source.get(cat, _FALLBACK_GENES.get(cat, "")), cat)
        return result

    # Fallback: LLM generation
    cat_list = "\n".join(
        f"- {cat}: {_CATEGORY_DESCRIPTIONS[cat]}"
        for cat in GENE_CATEGORIES
    )
    resp = await llm.generate(
        system=_SYSTEM,
        user=_INIT_PROMPT.format(category_list=cat_list),
        temperature=0.9,
        max_tokens=2048,
        **REWRITE_SAMPLING,
    )
    genes = _parse_gene_dict(resp.content)

    result = {}
    for cat in GENE_CATEGORIES:
        if cat == "mating":
            result[cat] = with_founder_condition(cat, rng.choice(_MATING_GENES))
        else:
            raw = genes.get(cat, "")
            screened = _screen_synthesis(raw, op="synthesize", category=cat) if raw else ""
            result[cat] = with_founder_condition(cat, screened or _FALLBACK_GENES[cat])
    return result


def founder_physiology(
    embedder: Embedder,
    config: Any,
    probes: list[tuple[str, list[str]]],
) -> Physiology:
    """The mean physiology of the founder archetypes, for fixed physiology.

    Each gene-bank archetype is built as a founder (founder file and founder
    conditions applied), with the mating alleles taken in turn. Each probe
    strength is measured as ``Creature.bear_strength`` measures it, and the stats
    and movement speed as a creature's are. The result is the mean of each over
    the archetypes, so it depends only on the founder pool, the embedder and the
    founder file, not on a run's seed.
    """
    bank = _get_gene_bank()
    if not bank:
        raise RuntimeError("fixed physiology needs the gene bank")
    strengths: dict[str, list[float]] = {query: [] for query, _ in probes}
    stats: list[EntityStats] = []
    speeds: list[float] = []
    for index, archetype in enumerate(bank):
        genes = {cat: _founder(archetype.get(cat, _FALLBACK_GENES.get(cat, "")), cat)
                 for cat in GENE_CATEGORIES if cat != "mating"}
        genes["mating"] = _founder(_MATING_GENES[index % len(_MATING_GENES)], "mating")
        retriever = Retriever(build_corpus(f"F{index}", genes), config=config)
        retriever._embedder = embedder
        retriever.build_index()
        for query, tags in probes:
            found = retriever.retrieve(query=query, context=Context(tags=list(tags)),
                                       top_k=1, threshold=0.0)
            strengths[query].append(found[0].similarity if found else 0.3)
        stats.append(extract_stats(genes, embedder))
        speeds.append(extract_skills(genes, embedder).speed_base)
    mean = lambda values: round(float(sum(values) / len(values)), 4)
    return Physiology(
        strengths={query: mean(values) for query, values in strengths.items()},
        stats=EntityStats(**{name: mean([getattr(s, name) for s in stats])
                             for name in EntityStats.__dataclass_fields__}),
        speed_base=mean(speeds),
    )


# Curated creature names — varied, memorable, no LLM needed
_CREATURE_NAMES = [
    "Blaze", "Pip", "Fern", "Rook", "Wisp", "Dart", "Moss", "Flint",
    "Ziggy", "Sage", "Bolt", "Dew", "Crag", "Fizz", "Reed", "Tumble",
    "Spark", "Nook", "Dash", "Clover", "Fang", "Mist", "Boing", "Cedar",
    "Honey", "Pebble", "Whirl", "Stone", "Sunny", "Drift", "Maple", "Bounce",
    "Briar", "Thorn", "Gust", "Puddle", "Flicker", "Burr", "Ember", "Gravel",
    "Thistle", "Brook", "Cinder", "Dune", "Frond", "Gale", "Hazel", "Ivy",
    "Juniper", "Kelp", "Lichen", "Marrow", "Nettle", "Ochre", "Prism", "Quill",
    "Sedge", "Tangle", "Umbra", "Vetch", "Wren", "Yarrow", "Zephyr", "Acorn",
]


async def generate_creature_name(llm: LLM | None, genes: dict[str, str], rng: random.Random | None = None) -> str:
    if llm is None:
        return (rng or random.Random()).choice(_CREATURE_NAMES)
    personality = genes.get("personality", "curious and friendly")
    try:
        resp = await llm.generate(
            system=_SYSTEM,
            user=_NAME_PROMPT.format(personality=personality[:200]),
            temperature=1.1,
            max_tokens=32,
            **REWRITE_SAMPLING,
        )
        raw = resp.content.strip()
        _m = re.search(r'\{[^{}]*"name"\s*:\s*"([^"]{2,20})"[^{}]*\}', raw)
        if _m:
            name = _m.group(1).strip()
            if name.isalpha():
                return name.capitalize()
        words = re.findall(r'\b[A-Za-z]{2,20}\b', raw)
        _SKIP = {"thinking","think","the","name","output","json","object",
                 "personality","give","cute","short","good","bad","example"}
        words = [w for w in reversed(words) if w.lower() not in _SKIP]
        name = words[0] if words else ""
        if 2 <= len(name) <= 20 and name.isalpha():
            return name.capitalize()
    except Exception:
        pass
    # Fallback to curated list if LLM fails
    _rng = rng or random.Random()
    return _rng.choice(_CREATURE_NAMES)

def _strip_markers(text: str) -> str:
    """Prose with action markers removed, and no stray space before punctuation."""
    return re.sub(r" +([.,;:!?])", r"\1", strip_actions(text))


def _log_interpretation(op: str, category: str, result: MarkerInterpretation) -> None:
    """Record what interpret mode expressed, and any model reply it threw away."""
    logger.debug(
        "%s/%s: expressed %s%s%s",
        op, category,
        [m.signature for m in result.inserted] or "no markers",
        f", rejected {list(result.rejected)}" if result.rejected else "",
        f", discarded ({result.discarded})" if result.discarded else "",
    )


async def _express(text: str, *, op: str, category: str) -> str:
    """Express markers from what ``text`` means, using the configured interpreter."""
    if _MARKER_INTERPRETER is None:
        raise RuntimeError(
            "BEAR_MARKER_MODE=interpret needs configure_marker_interpreter() at startup"
        )
    result = await _MARKER_INTERPRETER.interpret(text)
    _log_interpretation(op, category, result)
    return result.text


async def _interpret_blend(llm: LLM, category: str, content_a: str, content_b: str) -> str:
    """Blend two alleles' prose, then express markers from the blend's meaning.

    The parents' markers are stripped before the model sees them and are never
    copied to the child, so markers cannot accumulate across generations.
    """
    prose_a, prose_b = _strip_markers(content_a), _strip_markers(content_b)
    resp = await llm.generate(
        system=_SYSTEM,
        user=_BLEND_PROMPT.format(category=category, content_a=prose_a, content_b=prose_b),
        temperature=0.8,
        max_tokens=512,
        **REWRITE_SAMPLING,
    )
    result = _clean(resp.content)
    op = "blend"
    if not result:
        # The model returned nothing usable. Express both parents' prose together
        # rather than silently keeping one parent.
        result = f"{prose_a} {prose_b}"
        op = "blend_fallback"
    return await _express(result, op=op, category=category)


async def _interpret_mutation(llm: LLM, category: str, content: str) -> str:
    """Rewrite an allele's prose, then express markers from what it now means.

    A rewrite that drifts outside a marker's meaning loses that marker. That is
    loss of function, and whether selection prevents it is the experiment.
    """
    resp = await llm.generate(
        system=_SYSTEM,
        user=_MUTATE_PROMPT.format(category=category, content=_strip_markers(content)),
        temperature=0.9,
        max_tokens=512,
        **REWRITE_SAMPLING,
    )
    result = _clean(resp.content)
    if not result:
        return content  # nothing was rewritten, so the allele is unchanged
    return await _express(result, op="mutate", category=category)


async def blend_gene(llm: LLM, category: str, content_a: str, content_b: str) -> str:
    """Blend two parent alleles, conserving both parents' markers.

    In conserve mode the model blends the parents' prose, with markers stripped,
    and every distinct marker either parent carried goes back at the clause that
    fits it best (design/marker-expression.md). A blended allele can carry more
    markers than either parent: recombination of behavior, not averaging of it.
    """
    if MARKER_MODE == "interpret":
        return await _interpret_blend(llm, category, content_a, content_b)
    if not PRESERVE_MARKERS:
        resp = await llm.generate(
            system=_SYSTEM,
            user=_BLEND_PROMPT.format(category=category, content_a=content_a, content_b=content_b),
            temperature=0.8,
            max_tokens=512,
            **REWRITE_SAMPLING,
        )
        result = _clean(resp.content)
        return result if result else content_a

    prose_a, prose_b = _strip_markers(content_a), _strip_markers(content_b)
    resp = await llm.generate(
        system=_SYSTEM,
        user=_BLEND_PROMPT.format(category=category, content_a=prose_a, content_b=prose_b),
        temperature=0.8,
        max_tokens=512,
        **REWRITE_SAMPLING,
    )
    result = _clean(resp.content)
    op = "blend"
    if not result:
        # The model returned nothing usable. Place the markers in both parents'
        # prose rather than keep parent A alone, which would drop parent B.
        result = f"{prose_a} {prose_b}"
        op = "blend_fallback"
    # Paraphrase adds no markers. New behavior arrives only through spontaneous_gene.
    return _place(op, category, result, [content_a, content_b])


async def mutate_gene(llm: LLM, category: str, content: str) -> str:
    """Mutate an allele, conserving its markers.

    In conserve mode the model rewrites the prose freely, with markers stripped,
    and each marker the allele carried goes back at the clause that fits it best
    (design/marker-expression.md). A lineage's markers are not at risk from the
    mutation operator. Novel markers arrive through :func:`spontaneous_gene`,
    under vocabulary screening.
    """
    if MARKER_MODE == "interpret":
        return await _interpret_mutation(llm, category, content)
    if not PRESERVE_MARKERS:
        resp = await llm.generate(
            system=_SYSTEM,
            user=_MUTATE_PROMPT.format(category=category, content=content),
            temperature=0.9,
            max_tokens=512,
            **REWRITE_SAMPLING,
        )
        result = _clean(resp.content)
        return result if result else content

    resp = await llm.generate(
        system=_SYSTEM,
        user=_MUTATE_PROMPT.format(category=category, content=_strip_markers(content)),
        temperature=0.9,
        max_tokens=512,
        **REWRITE_SAMPLING,
    )
    result = _clean(resp.content)
    if not result:
        return content  # nothing was rewritten, so the allele is unchanged
    # Paraphrase adds no markers. New behavior arrives only through spontaneous_gene.
    return _place("mutate", category, result, content)


def _log_retention(op: str, category: str, *reports) -> None:
    """Record how much conservation the repair pass had to do.

    Re-insertions are the signal worth watching: they mean the model dropped a
    coupling it was told to preserve, which is the failure the operator exists to
    catch. Rejections mean it invented an unexecutable marker.
    """
    reinserted = sum(len(r.reinserted) for r in reports)
    rejected = [name for r in reports for name in r.rejected]
    if reinserted or rejected:
        logger.debug(
            "%s/%s: re-inserted %d conserved unit(s), rejected markers %s",
            op, category, reinserted, rejected or "none",
        )


async def spontaneous_gene(llm: LLM, category: str) -> str:
    """Generate a spontaneous (wholly novel) allele text from scratch.

    Unlike ``mutate_gene`` which produces a variation of an existing parent
    allele, ``spontaneous_gene`` invokes the LLM with no parent content,
    producing a gene text with no lineage relationship to any existing
    allele. Models rare spontaneous mutation events that introduce
    genuinely novel content into the gene pool.
    """
    resp = await llm.generate(
        system=_SYSTEM,
        user=_SPONTANEOUS_PROMPT.format(category=category),
        temperature=1.0,
        max_tokens=512,
        **REWRITE_SAMPLING,
    )
    result = _clean(resp.content)
    if not result:
        return _FALLBACK_GENES.get(category, "")
    if MARKER_MODE == "interpret":
        return await _express(result, op="synthesize", category=category)
    return _screen_synthesis(result, op="synthesize", category=category)


# ---------------------------------------------------------------------------
# Breeding dataclasses + async pipeline
# ---------------------------------------------------------------------------

@dataclass
class BreedRequest:
    parent_a_genes:    dict[str, str]
    parent_b_genes:    dict[str, str]
    parent_a_name:     str
    parent_b_name:     str
    parent_a_corpus:   Corpus
    parent_b_corpus:   Corpus
    parent_a_appear:   AppearanceParams
    parent_b_appear:   AppearanceParams
    parent_a_fitness:  float
    parent_b_fitness:  float
    child_name:        str
    child_id:          str
    spawn_x:           float
    spawn_y:           float
    generation:        int
    mutation_rate:     float = 0.15
    recombination:     str = "locus"    # "locus" | "blend" | "splice"
    ploidy:            str = "haploid"  # "haploid" | "diploid_dominant" | "diploid_codominant"
    # The parents' neutral shadow genomes, when the run carries them (H3 control).
    shadow_a_corpus:   Corpus | None = None
    shadow_b_corpus:   Corpus | None = None
    shadow_a_genes:    dict[str, str] | None = None
    shadow_b_genes:    dict[str, str] | None = None


@dataclass
class BreedResult:
    child_id:       str
    child_name:     str
    genes:          dict[str, str]
    corpus:         Corpus
    appearance:     AppearanceParams
    skills:         SkillSet
    stats:          EntityStats
    behavior:       BehaviorProfile
    spawn_x:        float
    spawn_y:        float
    generation:     int
    parent_a_name:  str
    parent_b_name:  str
    shadow_corpus:  Corpus | None = None
    shadow_genes:   dict[str, str] | None = None


def _make_locus_registry(ploidy: str) -> LocusRegistry:
    """Build a LocusRegistry with the appropriate dominance model."""
    dom_map = {
        "haploid":              Dominance.HAPLOID,
        "diploid_dominant":     Dominance.DOMINANT,
        "diploid_codominant":   Dominance.CODOMINANT,
    }
    dom = dom_map.get(ploidy, Dominance.HAPLOID)
    return LocusRegistry(loci=[
        GeneLocus(name=cat, position=i, dominance=dom)
        for i, cat in enumerate(GENE_CATEGORIES)
    ])


# One registry per ploidy, kept alive. express() caches on id(registry), so a
# registry built per call could be collected and its id reused.
_REGISTRIES: dict[str, LocusRegistry] = {}


def expressed_corpus(corpus: Corpus, ploidy: str) -> Corpus:
    """The instructions a creature with genotype ``corpus`` expresses: the corpus
    itself when haploid, else the alleles ``express()`` lets through. Retrieval,
    and so every decision, works on this."""
    if not ploidy.startswith("diploid"):
        return corpus
    registry = _REGISTRIES.setdefault(ploidy, _make_locus_registry(ploidy))
    out = Corpus()
    for inst in express(corpus, registry, locus_key="gene_category"):
        out.add(inst)
    return out


# Allele provenance. Every allele in a bred corpus carries metadata["origin"]:
# {"op": "inherited" | "mutated" | "spontaneous" | "blended", "parent": name,
# "from": allele id}. A founder allele has none. MUTATION_LOG lists every mutation
# with the markers before and after, which is the mutation spectrum measured in
# the run, and the genome it happened in ("real" or "shadow"). app.py writes it
# to the run log.
MUTATION_LOG: list[dict[str, Any]] = []


def allele_id(text: str) -> str:
    """A short, stable id for an allele's text."""
    return hashlib.sha1((text or "").encode("utf-8")).hexdigest()[:12]


def _record_mutation(locus: str, op: str, before: str, after: str, genome: str = "real") -> None:
    entry = {
        "locus": locus, "op": op, "marker_mode": MARKER_MODE, "genome": genome,
        "from": allele_id(before), "to": allele_id(after),
        "markers_before": _marker_signatures(before), "markers_after": _marker_signatures(after),
    }
    placements = _PLACEMENTS.pop(after, None)
    if placements is not None:
        # Conserve mode: each marker's fit to the text it was placed in.
        entry["placements"] = placements
    MUTATION_LOG.append(entry)


def _with_origins(corpus: Corpus, origins: dict, locus_key: str = "gene_category") -> Corpus:
    """A copy of ``corpus`` whose locus instructions carry an origin, looked up by
    ``(locus, allele)`` and then by ``locus``."""
    out = Corpus()
    for inst in corpus:
        meta = inst.metadata or {}
        loc = meta.get(locus_key)
        origin = origins.get((loc, meta.get("allele")), origins.get(loc)) if loc else None
        out.add(inst if origin is None else inst.model_copy(update={"metadata": {**meta, "origin": origin}}))
    return out


# The share of mutation events that write a new allele from nothing instead of
# rewriting the parent's. A spontaneous allele keeps none of the old allele's
# markers and not its condition, whatever the marker mode.
SPONTANEOUS_FRACTION = 0.3


def configure_spontaneous_fraction(fraction: float) -> None:
    """Set the share of mutation events that are spontaneous. Call once at startup.

    The default, 0.3, draws exactly as runs did before the share could be set.
    """
    global SPONTANEOUS_FRACTION
    if not 0.0 <= fraction <= 1.0:
        raise ValueError(f"the spontaneous fraction must be between 0 and 1, got {fraction}")
    SPONTANEOUS_FRACTION = float(fraction)


async def _mutate_corpus(
    corpus: Corpus,
    locus_key: str,
    mutation_rate: float,
    llm: LLM,
    rng: random.Random,
    genome: str = "real",
) -> Corpus:
    """Apply per-locus mutations to a (possibly diploid) corpus.

    For each locus, with probability *mutation_rate*, mutate one randomly
    chosen allele. All instructions sharing the same (locus, allele)
    receive the same mutated content so the diploid genotype stays
    self-consistent across template variants. Mutated alleles also receive
    a fresh dominance score (Beta-distributed, recessive-biased) so novel
    alleles enter the gene pool mostly as recessive carriers.
    """
    by_pair: dict[tuple[str, str | None], list[Instruction]] = {}
    other: list[Instruction] = []
    for inst in corpus:
        loc = inst.metadata.get(locus_key)
        if loc is None:
            other.append(inst)
            continue
        allele = inst.metadata.get("allele")
        by_pair.setdefault((loc, allele), []).append(inst)

    by_locus: dict[str, dict[str | None, list[Instruction]]] = {}
    for (loc, allele), insts in by_pair.items():
        by_locus.setdefault(loc, {})[allele] = insts

    mutated_text: dict[tuple[str, str | None], tuple[str, float]] = {}
    for loc, allele_map in by_locus.items():
        if rng.random() >= mutation_rate:
            continue
        chosen_allele = rng.choice(list(allele_map.keys()))
        seed_content = allele_map[chosen_allele][0].content
        if rng.random() < SPONTANEOUS_FRACTION:
            new_text = await spontaneous_gene(llm, loc)
            new_dominance = random_spontaneous_dominance(rng)
            op = "spontaneous"
        else:
            new_text = await mutate_gene(llm, loc, seed_content)
            new_dominance = random_mutation_dominance(rng)
            op = "mutated"
        _record_mutation(loc, op, seed_content, new_text, genome)
        mutated_text[(loc, chosen_allele)] = (new_text, new_dominance, op, seed_content)

    out = Corpus()
    for inst in other:
        out.add(inst)
    for (loc, allele), insts in by_pair.items():
        update = mutated_text.get((loc, allele))
        if update is None:
            for inst in insts:
                out.add(inst)
        else:
            new_text, new_dominance, op, seed_content = update
            for inst in insts:
                origin = {**(inst.metadata.get("origin") or {}), "op": op,
                          "from": allele_id(seed_content)}
                out.add(inst.model_copy(update={
                    "content": new_text,
                    "metadata": {**inst.metadata, "dominance": new_dominance, "origin": origin},
                }))
    return out


# The levels a breed marker can state, strongest first.
DESIRE_LEVELS = ("high", "medium", "low")
_DESIRE_RE = re.compile(r"\[!breed\((high|medium|low)\)\]")


def mating_desire(corpus: Corpus | None, ploidy: str = "haploid") -> str | None:
    """The strongest level stated by a breed marker among a creature's expressed
    mating alleles, or None when they state none."""
    if corpus is None:
        return None
    found = {m for inst in expressed_corpus(corpus, ploidy)
             if (inst.metadata or {}).get("gene_category") == "mating"
             for m in _DESIRE_RE.findall(inst.content or "")}
    return next((level for level in DESIRE_LEVELS if level in found), None)


def genotype_record(corpus: Corpus | None, locus_key: str = "gene_category") -> dict[str, list[dict[str, Any]]]:
    """Every allele a corpus carries, per locus: its label (``a`` or ``b``, or ``None``
    for a haploid gene), its text and its dominance score.

    The logged ``genes`` show only the expressed allele, so a diploid creature's
    hidden allele is visible only here. Each gene's template variants share one
    text, so an allele is listed once.
    """
    out: dict[str, list[dict[str, Any]]] = {}
    if corpus is None:
        return out
    seen: set[tuple] = set()
    for inst in corpus:
        meta = inst.metadata or {}
        locus = meta.get(locus_key)
        if not locus:
            continue
        key = (locus, meta.get("allele"), inst.content)
        if key in seen:
            continue
        seen.add(key)
        out.setdefault(locus, []).append({
            "allele": meta.get("allele"), "id": allele_id(inst.content), "text": inst.content,
            "conditions": gene_conditions(inst.content),
            "dominance": meta.get("dominance"), "origin": meta.get("origin"),
        })
    return out


def _extract_genes_dict(
    corpus: Corpus,
    is_diploid: bool,
    registry: LocusRegistry,
    locus_key: str = "gene_category",
) -> dict[str, str]:
    """Derive a haploid-view ``dict[locus -> text]`` summary from a corpus.

    For diploid corpora, uses the expressed phenotype (so dominance rules
    are honored). For haploid corpora, reads directly from the corpus.
    The corpus remains the genotype source of truth — this dict is only
    for prompt construction, appearance/skill extraction, and logging.
    """
    if is_diploid:
        insts_iter: list[Instruction] = list(express(corpus, registry, locus_key=locus_key))
    else:
        insts_iter = list(corpus)

    out: dict[str, str] = {}
    for inst in insts_iter:
        cat = inst.metadata.get(locus_key)
        if cat and cat not in out:
            out[cat] = inst.content
    return out


async def inherit_genome(
    parents: tuple[Corpus, Corpus],
    parent_genes: tuple[dict[str, str], dict[str, str]],
    parent_names: tuple[str, str],
    child_name: str,
    *,
    recombination: str,
    ploidy: str,
    mutation_rate: float,
    llm: LLM | None,
    rng: random.Random,
    genome: str = "real",
) -> tuple[Corpus, dict[str, str]]:
    """One genome's inheritance: recombination, then mutation.

    Returns the child's corpus, which is its genotype, and the gene texts it
    expresses. The real genome and the neutral shadow both pass through here, so
    the shadow is inherited by exactly the same rules. ``genome`` labels the
    mutation log.

    Diploid inheritance (locus or splice recombination):
      1. Meiosis + fertilisation: bear.evolution.breed() segregates one
         allele per parent per locus and pairs the two gametes, producing
         a diploid child corpus with allele "a" from parent A's drawn
         allele and allele "b" from parent B's.
      2. Mutation: applied per (locus, allele) on the bred corpus.
      3. The corpus is the genotype source of truth; child_genes is a
         haploid-view summary derived from the expressed phenotype.
    """
    corpus_a, corpus_b = parents
    genes_a, genes_b = parent_genes
    name_a, name_b = parent_names
    recomb = recombination
    is_diploid = ploidy.startswith("diploid")
    registry = _make_locus_registry(ploidy)

    if recomb == "blend":
        # LLM-mediated blending: produces one new text per locus, then
        # rebuild a (haploid-shaped) corpus. Diploid + blend is treated as
        # homozygous — both alleles would carry the same blended text, so
        # we just emit a single-allele corpus and let express() pass it
        # through unchanged.
        child_genes: dict[str, str] = {}
        origins: dict[str, dict[str, Any]] = {}
        blend_tasks = []
        blend_cats = []
        for cat in GENE_CATEGORIES:
            has_a = cat in genes_a
            has_b = cat in genes_b
            if has_a and has_b:
                blend_cats.append(cat)
                blend_tasks.append(blend_gene(llm, cat, genes_a[cat], genes_b[cat]))
                origins[cat] = {"op": "blended", "parent": [name_a, name_b]}
            elif has_a:
                child_genes[cat] = genes_a[cat]
                origins[cat] = {"op": "inherited", "parent": name_a}
            elif has_b:
                child_genes[cat] = genes_b[cat]
                origins[cat] = {"op": "inherited", "parent": name_b}
            else:
                child_genes[cat] = _FALLBACK_GENES.get(cat, "")
        if blend_tasks:
            blend_results = await asyncio.gather(*blend_tasks)
            for cat, result in zip(blend_cats, blend_results):
                child_genes[cat] = result

        for cat in GENE_CATEGORIES:
            if rng.random() < mutation_rate:
                before = child_genes.get(cat, "")
                if rng.random() < SPONTANEOUS_FRACTION:
                    child_genes[cat] = await spontaneous_gene(llm, cat)
                    op = "spontaneous"
                else:
                    child_genes[cat] = await mutate_gene(llm, cat, before)
                    op = "mutated"
                _record_mutation(cat, op, before, child_genes[cat], genome)
                origins[cat] = {**origins.get(cat, {}), "op": op, "from": allele_id(before)}

        corpus = _with_origins(build_corpus(child_name, child_genes), origins)

    else:
        # Locus-based or splice: use bear.evolution.breed. Bear handles
        # meiosis internally for diploid parents (segregates one allele
        # per parent per locus before pairing), so we just pass the
        # parent corpora through.
        if recomb == "splice":
            # Splice: legacy per-instruction crossover (no locus grouping)
            config = BreedingConfig(
                crossover_rate=0.5,
                seed=rng.randint(0, 2**31),
                scope_to_child=False,
                name_tags=NAMES_IN_MATCH,
            )
        else:
            # Locus-based: per-category selection with registry
            config = BreedingConfig(
                crossover_rate=0.5,
                locus_key="gene_category",
                locus_registry=registry,
                crossover_method=CrossoverMethod.TAGGED,
                scope_to_child=False,
                seed=rng.randint(0, 2**31),
                name_tags=NAMES_IN_MATCH,
            )
        # Pass child_name as custom_persona to neutralise bear's recursive
        # default persona template, which embeds both parents' full persona
        # content into the child and grows the persona instruction's content
        # exponentially across generations (~2^N). The four personality-
        # adjacent gene loci (personality, social_style, reaction_pattern,
        # movement_style) already segregate Mendelian-style under the
        # configured ploidy, so polygenic personality blending is preserved
        # without the recursive PERSONA growth.
        breed_result = breed(
            corpus_a,
            corpus_b,
            child_name,
            name_a,
            name_b,
            config=config,
            custom_persona=child_name,
        )
        if not NAMES_IN_MATCH:
            # The persona entry's text is the child's name and it can never
            # act (brain.is_actionable), so it only put the name in the match.
            breed_result.child.remove(f"{child_name}-persona")

        # Record where each allele came from: a diploid allele's label names its
        # parent, and a haploid locus's choice names the parent it was taken from.
        parent_of = {"a": name_a, "b": name_b}
        origins: dict[tuple, dict[str, Any]] = {}
        for inst in breed_result.child:
            loc = (inst.metadata or {}).get("gene_category")
            if not loc:
                continue
            allele = inst.metadata.get("allele")
            choice = breed_result.locus_choices.get(loc)
            parent = parent_of.get(allele) or (
                choice if choice in (name_a, name_b) else None)
            origins[(loc, allele)] = {"op": "inherited", "parent": parent}

        # Trust bear's bred corpus and mutate it per (locus, allele).
        corpus = await _mutate_corpus(
            _with_origins(breed_result.child, origins), "gene_category",
            mutation_rate, llm, rng, genome,
        )

        # Derive haploid-view child_genes from the expressed phenotype
        # (used for prompts, appearance/skill/stat extraction, logging).
        child_genes = _extract_genes_dict(corpus, is_diploid, registry)
        for cat in GENE_CATEGORIES:
            if cat not in child_genes:
                child_genes[cat] = (genes_a.get(cat)
                                    or genes_b.get(cat)
                                    or _FALLBACK_GENES.get(cat, ""))

    return corpus, child_genes


async def breed_offspring(
    request: BreedRequest,
    llm: LLM,
    embedder: Embedder,
    rng: random.Random,
    bear_config: Config | None = None,
    shadow_rng: random.Random | None = None,
) -> BreedResult:
    """Full breeding pipeline supporting three recombination methods and ploidy modes.

    The genome comes from ``inherit_genome``. When the request carries the
    parents' shadow genomes, the child's shadow is inherited the same way, drawing
    on ``shadow_rng`` so that it does not shift the real genome's random draws.
    """
    recomb = request.recombination
    is_diploid = request.ploidy.startswith("diploid")
    registry = _make_locus_registry(request.ploidy)
    rules = dict(recombination=recomb, ploidy=request.ploidy,
                 mutation_rate=request.mutation_rate, llm=llm)
    names = (request.parent_a_name, request.parent_b_name)
    corpus, child_genes = await inherit_genome(
        (request.parent_a_corpus, request.parent_b_corpus),
        (request.parent_a_genes, request.parent_b_genes),
        names, request.child_name, rng=rng, **rules,
    )
    shadow_corpus = shadow_genes = None
    if request.shadow_a_corpus is not None and request.shadow_b_corpus is not None:
        shadow_corpus, shadow_genes = await inherit_genome(
            (request.shadow_a_corpus, request.shadow_b_corpus),
            (request.shadow_a_genes or {}, request.shadow_b_genes or {}),
            names, request.child_name, rng=shadow_rng or rng, genome="shadow", **rules,
        )

    # --- Step 4: Appearance, skills, stats, behavior ---
    total   = request.parent_a_fitness + request.parent_b_fitness
    t_blend = 0.5 if total == 0 else request.parent_b_fitness / total
    shape   = AppearanceParams.lerp_shape(request.parent_a_appear, request.parent_b_appear, t_blend)
    colors  = extract_appearance(child_genes, embedder)
    appearance = AppearanceParams(
        body_radius   = shape.body_radius,
        head_scale    = shape.head_scale,
        limb_length   = shape.limb_length,
        tail_length   = shape.tail_length,
        ear_pointy    = shape.ear_pointy,
        primary_hue   = colors.primary_hue,
        secondary_hue = colors.secondary_hue,
        tail_hue      = colors.tail_hue,
        limb_hue      = colors.limb_hue,
    )

    skills = extract_skills(child_genes, embedder)
    stats  = extract_stats(child_genes, embedder)

    # For diploid, compute behavior profile from expressed phenotype only
    if is_diploid and recomb != "blend":
        expressed_insts = express(corpus, registry, locus_key="gene_category")
        expressed_corpus = Corpus()
        for inst in expressed_insts:
            expressed_corpus.add(inst)
        cfg = bear_config or Config(embedding_backend=EmbeddingBackend.NUMPY, mandatory_tags=[],
                                    **retrieval_settings())
        behavior = compute_behavior_profile(expressed_corpus, cfg, shared_embedder=embedder)
    else:
        cfg = bear_config or Config(embedding_backend=EmbeddingBackend.NUMPY, mandatory_tags=[],
                                    **retrieval_settings())
        behavior = compute_behavior_profile(corpus, cfg, shared_embedder=embedder)

    return BreedResult(
        child_id      = request.child_id,
        child_name    = request.child_name,
        genes         = child_genes,
        corpus        = corpus,
        appearance    = appearance,
        skills        = skills,
        stats         = stats,
        behavior      = behavior,
        spawn_x       = request.spawn_x,
        spawn_y       = request.spawn_y,
        generation    = request.generation,
        parent_a_name = request.parent_a_name,
        parent_b_name = request.parent_b_name,
        shadow_corpus = shadow_corpus,
        shadow_genes  = shadow_genes,
    )


def _build_diploid_corpus(
    name: str,
    child_genes: dict[str, str],
    parent_a_genes: dict[str, str],
    parent_b_genes: dict[str, str],
    registry: LocusRegistry,
) -> Corpus:
    """Build a diploid corpus carrying both parents' alleles at each locus."""
    corpus = Corpus()
    for cat in BEHAVIOR_CATEGORIES:
        allele_a = parent_a_genes.get(cat, "")
        allele_b = parent_b_genes.get(cat, "")
        if not allele_a and not allele_b:
            continue
        templates = _CORPUS_TEMPLATES.get(cat, [])
        for idx, entry in enumerate(templates):
            scope_tags = situation_tags(entry[0])
            content_template = entry[1]
            req_tags = situation_tags(entry[2]) if len(entry) > 2 else []
            # Allele A
            if allele_a:
                prompt_a = content_template.format(gene_text=allele_a)
                corpus.add(Instruction(
                    id       = f"{name}-{cat}-{idx}-a",
                    type     = InstructionType.DIRECTIVE,
                    priority = _CATEGORY_PRIORITY.get(cat, 60),
                    content  = allele_a,
                    scope    = ScopeCondition(tags=scope_tags, required_tags=req_tags),
                    tags     = ([name] if NAMES_IN_MATCH else []) + [cat, f"cat:{cat}"] + scope_tags,
                    metadata = {"gene_category": cat, "situation_idx": idx,
                                **_rage_flag(cat, idx),
                                "prompt": prompt_a, "allele": "a"},
                ))
            # Allele B
            if allele_b and allele_b != allele_a:
                prompt_b = content_template.format(gene_text=allele_b)
                corpus.add(Instruction(
                    id       = f"{name}-{cat}-{idx}-b",
                    type     = InstructionType.DIRECTIVE,
                    priority = _CATEGORY_PRIORITY.get(cat, 60),
                    content  = allele_b,
                    scope    = ScopeCondition(tags=scope_tags, required_tags=req_tags),
                    tags     = ([name] if NAMES_IN_MATCH else []) + [cat, f"cat:{cat}"] + scope_tags,
                    metadata = {"gene_category": cat, "situation_idx": idx,
                                **_rage_flag(cat, idx),
                                "prompt": prompt_b, "allele": "b"},
                ))
    return corpus


async def breeding_worker(
    llm: LLM,
    embedder: Embedder,
    breed_queue: asyncio.Queue,
    birth_queue: asyncio.Queue,
    rng: random.Random,
    bear_config: Config | None = None,
    shadow_rng: random.Random | None = None,
):
    """Background task: pulls BreedRequests, runs pipeline, pushes BreedResults."""
    while True:
        request: BreedRequest = await breed_queue.get()
        try:
            result = await breed_offspring(request, llm, embedder, rng, bear_config, shadow_rng)
            await birth_queue.put(result)
            logger.info(
                "Bred %s from %s x %s",
                result.child_name, result.parent_a_name, result.parent_b_name,
            )
        except Exception as e:
            logger.error("Breeding failed for %s: %s", request.child_name, e)
        finally:
            breed_queue.task_done()
