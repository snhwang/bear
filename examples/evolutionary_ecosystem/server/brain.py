"""BEAR Brain Engine for Evolutionary Ecosystem — Dual-Path Decision System.

Slow path: LLM generates dialogue and complex interactions on trigger events.
Fast path lives in sim.py (behavior profile scores drive movement every tick).

Architecture:
- CreatureAgent: implements EntityAgent ABC for a single Creature
- BrainEngine: async loop, fires concurrent brain ticks across all agents
- Markers: [!wander], [!approach(id=X)], [!roll], [!circle], [!sprint],
           [!sneak], [!effect(X)], [!thought(text)], [!breed(id=X)]
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import math
import os
import random
import re
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from bear import Corpus, Retriever, Context
from bear.config import Config
from bear.checks import Check, CheckAnswer, Checks, conditions
from bear.models import Instruction, InstructionType, ScopeCondition, ScoredInstruction
from bear.llm import LLM
from bear.retriever import Embedder

from . import sim as _sim_module
from .gene_engine import CHECKS, allele_id, situation_tags
from . import gene_engine as _gene_module
from .sim import (
    Creature, World,
    SPEED_MAP, VALID_ANIMATIONS, VALID_MOODS, VALID_EFFECTS,
    WORLD_W, WORLD_H, distance,
    PREDATOR_DRIVE_OFF_RANGE, BREED_DISTANCE, BREED_COOLDOWN, BREED_HAPPINESS, STARVING_ENERGY,
    HUNGER_THRESHOLD, DANGER_RANGE,
    hide_spot, is_sheltered, nearest_cover, density_factor, desire_effect,
    WorldItem, FoodItem,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Item BEAR corpus
# ---------------------------------------------------------------------------

_ITEM_INSTRUCTIONS = [
    ("ball",    ["ball_nearby", "play"],
     "The ball is here! Kick it, chase it, and invite others to play — it's irresistible. "
     "You want to kick the ball or suggest playing with it."),
    ("food",    ["food_nearby", "eat", "hungry"],
     "There is food nearby! You feel hungry and want to eat it right away. "
     "Eating will make you feel much better."),
    ("flower",  ["flower_nearby", "beauty", "calm"],
     "A pretty flower is here. It makes you feel calm and peaceful. "
     "You could stop to admire it or mention how nice it smells."),
    ("tree",    ["tree_nearby", "shelter", "rest"],
     "A large tree stands nearby — good for shade, resting under, or meeting by. "
     "You could suggest resting here or using it as a landmark."),
    ("rock",    ["rock_nearby", "explore"],
     "A boulder is nearby, big enough to hide behind if a predator comes. "
     "You could rest against it or use it as a landmark."),
]

_ITEM_CORPUS: Corpus | None = None
_ITEM_RETRIEVER: Retriever | None = None


def _get_item_retriever(config: Config, embedder: Embedder | None) -> Retriever:
    global _ITEM_CORPUS, _ITEM_RETRIEVER
    if _ITEM_RETRIEVER is not None:
        return _ITEM_RETRIEVER

    _ITEM_CORPUS = Corpus()
    for item_type, scope_tags, content in _ITEM_INSTRUCTIONS:
        _ITEM_CORPUS.add(Instruction(
            id       = f"item_{item_type}",
            type     = InstructionType.DIRECTIVE,
            priority = 50,
            content  = content,
            scope    = ScopeCondition(tags=scope_tags),
            tags     = [item_type] + scope_tags,
        ))

    _ITEM_RETRIEVER = Retriever(_ITEM_CORPUS, config=config)
    if embedder is not None:
        _ITEM_RETRIEVER._embedder = embedder
    _ITEM_RETRIEVER.build_index()
    return _ITEM_RETRIEVER


# ---------------------------------------------------------------------------
# Marker parsing
# ---------------------------------------------------------------------------

MARKER_RE = re.compile(r"\[!(\w+)(?:\(([^)]*)\))?\]")


def parse_markers(text: str) -> list[tuple[str, str | None]]:
    return [(m.group(1), m.group(2)) for m in MARKER_RE.finditer(text)]


def strip_markers(text: str) -> str:
    cleaned = MARKER_RE.sub("", text)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    return cleaned.strip()


# Markers that change what a creature shows or says, not what it does.
NON_BEHAVIORAL_MARKERS = {"mood", "effect", "thought", "on"}   # on(...) says when, not what


# Whether a gene with no behavioral marker acts on its situation template's
# markers. On, a template's markers are a default. Off, such a gene cannot act,
# so losing a marker loses the function. The rage template acts either way, because its markers are the
# phenotype of rabies, a disease, not a default for a gene.
TEMPLATE_DEFAULTS = True


def configure_template_defaults(on: bool) -> None:
    """Turn template defaults on or off. Call once at startup."""
    global TEMPLATE_DEFAULTS
    TEMPLATE_DEFAULTS = bool(on)


def decision_text(instruction: Instruction) -> str:
    """The text a BEAR decision is made from.

    The gene's own text when it carries a behavioral marker, otherwise its
    situation template. A gene's markers are the allele. A template's markers are
    only a default for a gene that carries none,
    and only while TEMPLATE_DEFAULTS is on. The rage template always acts.
    """
    gene = instruction.content or ""
    if any(command not in NON_BEHAVIORAL_MARKERS for command, _ in parse_markers(gene)):
        return gene
    metadata = instruction.metadata or {}
    if TEMPLATE_DEFAULTS or metadata.get("rage"):
        return metadata.get("prompt", gene)
    return gene


def markers_to_decision(
    markers: list[tuple[str, str | None]],
    creature: Creature,
    world: World,
    rng: random.Random,
) -> dict[str, Any]:
    result: dict[str, Any] = {}

    for command, args_str in markers:
        args = args_str.strip() if args_str else ""

        if command == "wander":
            result["target_x"] = rng.uniform(1.0, WORLD_W - 1.0)
            result["target_y"] = rng.uniform(1.0, WORLD_H - 1.0)
            result["animation"] = "walk"
            result["intent"] = "wandering"

        elif command == "approach":
            target_id = None
            if args.startswith("id="):
                target_id = args[3:].strip()
            elif args == "nearest":
                best, best_d = None, float("inf")
                for other in world.creatures.values():
                    if other.id == creature.id:
                        continue
                    d = distance(creature.x, creature.y, other.x, other.y)
                    if d < best_d:
                        best_d = d
                        best = other
                if best:
                    target_id = best.id
            elif args.startswith("item="):
                item_type = args[5:].strip().lower()
                best_x, best_y, best_d = None, None, float("inf")
                # Search static world items
                for item in world.items.values():
                    if item.type == item_type and item.active:
                        d = distance(creature.x, creature.y, item.x, item.y)
                        if d < best_d:
                            best_d = d
                            best_x, best_y = item.x, item.y
                # Also search spawned food for "food" type
                if item_type == "food":
                    for food in world.food:
                        d = distance(creature.x, creature.y, food.x, food.y)
                        if d < best_d:
                            best_d = d
                            best_x, best_y = food.x, food.y
                if best_x is not None:
                    result["target_x"] = best_x
                    result["target_y"] = best_y
                    result["animation"] = "walk"
                    result["intent"]    = f"going to {item_type}"
                    dx = best_x - creature.x
                    dy = best_y - creature.y
                    if math.hypot(dx, dy) > 0.1:
                        result["face_heading"] = math.atan2(dy, dx)

            if target_id and target_id in world.creatures:
                other = world.creatures[target_id]
                result["target_x"] = other.x
                result["target_y"] = other.y
                result["animation"] = "walk"
                result["intent"] = f"approaching {other.name}"
                dx = other.x - creature.x
                dy = other.y - creature.y
                if math.hypot(dx, dy) > 0.1:
                    result["face_heading"] = math.atan2(dy, dx)

        elif command == "roll":
            result["animation"] = "roll"
            result["intent"] = "rolling"

        elif command == "circle":
            cx, cy = creature.x, creature.y
            radius = 1.5
            points = []
            for i in range(8):
                angle = 2 * math.pi * i / 8
                px = max(0.5, min(WORLD_W - 0.5, cx + radius * math.cos(angle)))
                py = max(0.5, min(WORLD_H - 0.5, cy + radius * math.sin(angle)))
                points.append({"x": px, "y": py})
            result["circle_waypoints"] = points
            result["animation"] = "circle"
            result["intent"] = "circling"

        elif command == "sprint":
            result["animation"] = "sprint"
            result["intent"] = "sprinting"
            if not result.get("target_x"):
                result["target_x"] = rng.uniform(1.0, WORLD_W - 1.0)
                result["target_y"] = rng.uniform(1.0, WORLD_H - 1.0)

        elif command == "sneak":
            result["animation"] = "sneak"
            result["intent"] = "sneaking"
            if not result.get("target_x"):
                result["target_x"] = rng.uniform(1.0, WORLD_W - 1.0)
                result["target_y"] = rng.uniform(1.0, WORLD_H - 1.0)

        elif command == "effect":
            if args in VALID_EFFECTS:
                result["effect"] = args

        elif command == "thought":
            if args:
                result["thought"] = args

        elif command == "busy":
            try:
                val = float(args)
                result["busy_seconds"] = max(0.0, min(10.0, val))
            except (ValueError, TypeError):
                pass

        elif command == "happiness":
            try:
                val = int(float(args))
                result["happiness_delta"] = max(-20, min(20, val))
            except (ValueError, TypeError):
                pass

        elif command == "mood":
            if args in VALID_MOODS:
                result["mood"] = args

        elif command == "breed":
            # A stated level of interest still mates with the nearest partner. The
            # level acts through readiness, read at birth (sim.DESIRE_EFFECTS).
            if args in ("nearest", "", "high", "medium", "low"):
                result["breed_nearest"] = True
            elif args.startswith("id="):
                result["breed_target"] = args[3:].strip()

        elif command == "challenge":
            if args == "nearest" or not args:
                result["challenge_nearest"] = True
            elif args.startswith("id="):
                result["challenge_target"] = args[3:].strip()

        elif command == "hide":
            # Head for the nearest boulder. sim.tick then keeps it between the
            # creature and the predator.
            rock = nearest_cover(creature, world)
            if rock is not None:
                result["target_x"], result["target_y"] = hide_spot(creature, world, rock)
                result["cover_id"] = rock.id
            result["animation"] = "walk"
            result["intent"]    = "hiding"
            result["hide"]      = True

        elif command == "flee":
            result["animation"] = "sprint"
            result["intent"]    = "fleeing"
            result["flee"]      = True

        elif command == "freeze":
            # Stop where it is. Clears what earlier markers set; later ones win.
            for key in ("target_x", "target_y", "circle_waypoints", "flee", "rally",
                        "hide", "cover_id", "face_heading"):
                result.pop(key, None)
            result["animation"] = "freeze"
            result["intent"]    = "freezing"
            result["freeze"]    = True

        elif command == "rally":
            result["animation"] = "sprint"
            result["intent"]    = "rallying"
            result["rally"]     = True

        else:
            logger.debug("Unknown marker: %s", command)

    return result


# ---------------------------------------------------------------------------
# Decision dataclass
# ---------------------------------------------------------------------------


@dataclass
class CreatureDecision:
    target_x:         float | None       = None
    target_y:         float | None       = None
    animation:        str | None         = None
    mood:             str | None         = None
    effect:           str | None         = None
    thought:          str | None         = None
    speak_to:         str | None         = None
    face_heading:     float | None       = None
    intent:           str                = ""
    busy_seconds:     float              = 0.0
    happiness_delta:  int                = 0
    circle_waypoints: list[dict] | None  = None
    breed_target:     str | None         = None
    breed_nearest:    bool               = False
    challenge_target: str | None         = None
    challenge_nearest: bool              = False
    flee:             bool               = False
    rally:            bool               = False
    hide:             bool               = False
    freeze:           bool               = False
    cover_id:         str | None         = None


# ---------------------------------------------------------------------------
# EntityAgent ABC
# ---------------------------------------------------------------------------


class EntityAgent(ABC):
    def __init__(self, entity_id: str):
        self.entity_id           = entity_id
        self.last_trigger:   str | None = None
        self.last_decision_time: float  = 0.0

    @abstractmethod
    def get_creature(self, world: World) -> Creature | None: ...

    @abstractmethod
    def is_busy(self, world: World) -> bool: ...

    @abstractmethod
    def determine_trigger(self, world: World) -> str: ...

    @abstractmethod
    def needs_update(self, world: World, trigger: str) -> bool: ...

    @abstractmethod
    def build_context(self, world: World, trigger: str) -> Context: ...

    @abstractmethod
    def build_query(self, world: World, trigger: str) -> str: ...

    def build_speech_prompt(self, world: World, trigger: str) -> str:
        """The language model's prompt for a social reply. By default the query."""
        return self.build_query(world, trigger)

    @abstractmethod
    def get_system_prompt(self, guidance: str) -> str: ...

    @abstractmethod
    def make_decision(self, text: str, world: World) -> CreatureDecision: ...

    @abstractmethod
    def make_fallback_decision(
        self, scored: list[ScoredInstruction], world: World,
    ) -> CreatureDecision: ...

    @abstractmethod
    def apply_decision(
        self, world: World, decision: CreatureDecision, current_time: float,
    ) -> None: ...


# ---------------------------------------------------------------------------
# NPC system prompt — includes epoch/weather/energy/HP context
# ---------------------------------------------------------------------------

NPC_SYSTEM_PROMPT = """\
You are {name}. Personality: {personality}. Social style: {social_style}.
Mood: {mood} | Happiness: {happiness:.0f}/100 | Energy: {energy:.0f}/100 | HP: {hp:.0f}/100
Environment: Epoch={epoch}, Weather={weather}
STANDING RULE: Always watch for predator warnings. If a predator is attacking, \
IMMEDIATELY override all other behavior and use [!flee], [!hide] or [!rally] — no exceptions.
{items_context}{priority_alert}=== BEHAVIORAL DIRECTIVE ===
{guidance}
===
{social_context}
OUTPUT FORMAT — follow exactly:
1. Write the words {name} speaks aloud (dialogue only, 8 words or fewer).
   - No narration, no stage directions, no quotes, no name prefix like "{name} said:"
   - You MAY mention items from "Nearby" above; do NOT invent anything else
   - Personality shapes tone (bold=blunt, shy=hesitant, hostile=cold, friendly=warm)
2. On the SAME line, add exactly 1-2 closed markers:
   Normal: [!approach(nearest)] [!approach(item=ball)] [!approach(item=food)] [!approach(item=flower)]
   [!approach(item=tree)] [!wander] [!roll] [!circle] [!sneak] [!sprint]
   [!mood(happy|playful|cautious|excited|annoyed)] [!effect(hearts|sparkles|exclamation|question_mark)]
   Danger: [!flee] [!hide] [!rally] [!challenge(nearest)]

CORRECT examples (copy this format exactly):
  Hey Zara, good to see you! [!approach(nearest)] [!mood(happy)]
  Leave me alone. [!sneak] [!mood(annoyed)]
  That food looks tasty! [!approach(item=food)] [!mood(playful)]
  DANGER! Run everyone! [!flee] [!mood(cautious)]
  Stand together, drive it off! [!rally] [!mood(excited)]
  Back off! This is mine! [!challenge(nearest)] [!mood(annoyed)]
WRONG (do not do this):
  "Hey Zara!" — no quotes
  Zara says happily, "..." — no narration
  The butterflies flutter... — no invented things
"""

NPC_GENERIC_PROMPT = """\
You are {name}. Mood: {mood} | Happiness: {happiness:.0f}/100
{items_context}
{social_context}
OUTPUT FORMAT — follow exactly:
1. Write the words {name} speaks aloud (dialogue only, 8 words or fewer).
   - No narration, no stage directions, no quotes
   - You MAY mention items from "Nearby"; do NOT invent anything else
2. On the SAME line, add exactly 1-2 closed markers:
   [!approach(nearest)] [!approach(item=ball)] [!approach(item=food)] [!approach(item=flower)]
   [!approach(item=tree)] [!wander] [!mood(happy|playful|cautious|excited|annoyed)]

CORRECT examples:
  Hi there, nice to see you! [!approach(nearest)] [!mood(happy)]
  I feel like wandering. [!wander] [!mood(neutral)]
"""

NPC_SOCIAL_GREETING = """\
{other_name} just walked up to you. Greet them. ({other_name}: {other_personality})
"""

NPC_SOCIAL_CHAT = """\
{other_name} said: "{other_speech}" — reply to them. ({other_name}: {other_personality})
"""

NPC_SOCIAL_HAPPY_PAIR = """\
You and {other_name} are close and both happy. Show warmth toward {other_name}.
"""

NPC_SOCIAL_CHAT_IDLE = """\
{other_name} is hanging out nearby. Make casual conversation — comment on the \
weather, your surroundings, how you're feeling, or just say something friendly. \
({other_name}: {other_personality})
"""


# ---------------------------------------------------------------------------
# CreatureAgent
# ---------------------------------------------------------------------------

IDLE_REEVAL_INTERVAL   = 2.0   # BEAR retrieval drives movement, needs to be responsive
SOCIAL_REEVAL_INTERVAL = 12.0
SOCIAL_RANGE           = 4.0


class CreatureAgent(EntityAgent):
    """BEAR-driven behavioral agent for one NPC creature."""

    def __init__(
        self,
        creature_id: str,
        retriever: Retriever,
        llm: LLM | None,
        rng: random.Random,
    ):
        super().__init__(creature_id)
        self.retriever = retriever
        self.llm       = llm
        self.rng       = rng
        self._last_creature: Creature | None = None
        self._greeted: dict[str, float] = {}
        self._social_target: str | None = None
        self.last_source: Instruction | None = None   # what the last marker decision came from
        self.last_checks: dict[str, float] = {}       # checks that fired at the last trigger, with urgency
        self.last_answers: dict[str, dict] = {}       # each check asked, for the action log
        self.last_decided: str | None = None          # the check that made the last decision

    def get_creature(self, world: World) -> Creature | None:
        return world.creatures.get(self.entity_id)

    def is_busy(self, world: World) -> bool:
        c = self.get_creature(world)
        return c.is_busy(world.t) if c else False

    def _nearest_other(self, world: World) -> tuple[Creature | None, float]:
        c = self.get_creature(world)
        if not c:
            return None, float("inf")
        best, best_d = None, float("inf")
        for other in world.creatures.values():
            if other.id == c.id:
                continue
            d = distance(c.x, c.y, other.x, other.y)
            if d < best_d:
                best_d = d
                best = other
        return best, best_d

    def determine_trigger(self, world: World) -> str:
        c = self.get_creature(world)
        if not c:
            return "idle"

        if c.is_rabid:
            return "enraged"

        # The regular checks: danger, weather, hunger, breeding. The most urgent
        # one that fires decides. With none firing, the general check does.
        other, d = self._nearest_other(world)
        self.last_checks = check_urgencies(c, world, other, d)
        if self.last_checks:
            return CHECK_TRIGGER[next(iter(self.last_checks))]

        if other is None:
            return "idle"

        if d < SOCIAL_RANGE:
            self._social_target = other.id
            last_t = self._greeted.get(other.id, 0.0)
            if world.t - last_t >= SOCIAL_REEVAL_INTERVAL:
                return "greeting"
            if c.happiness >= 35 and world.t - self.last_decision_time >= 15.0:
                return "chat"

        return "idle"

    def needs_update(self, world: World, trigger: str) -> bool:
        if trigger != self.last_trigger:
            return True
        if trigger in ("greeting", "chat"):
            return True
        if trigger == "breed":
            return world.t - self.last_decision_time >= 5.0
        if trigger == "enraged":
            return world.t - self.last_decision_time >= 3.0
        if trigger == "predator":
            return world.t - self.last_decision_time >= 1.0
        if trigger == "weather":
            return world.t - self.last_decision_time >= 3.0
        if trigger == "hunger":
            return world.t - self.last_decision_time >= 3.0
        if trigger == "other_nearby":
            return world.t - self.last_decision_time >= 6.0
        if trigger == "idle":
            return world.t - self.last_decision_time >= IDLE_REEVAL_INTERVAL
        return False

    def build_context(self, world: World, trigger: str) -> Context:
        c = self.get_creature(world)
        if not c:
            return Context(tags=["idle"], domain="evolutionary_ecosystem")

        tags = [trigger]
        tags.append(f"mood_{c.mood}")

        # Always include general behavioral context
        tags += ["wander", "general"]

        if c.happiness >= 75:
            tags.append("happy")
        elif c.happiness < 35:
            tags.append("unhappy")

        if c.skills.can_roll:     tags.append("skill_rolling")
        if c.skills.tight_circle: tags.append("skill_circle")
        if c.skills.bounce_gait:  tags.append("skill_bounce")
        if c.skills.can_sneak:    tags.append("skill_sneak")

        if trigger in ("greeting", "other_nearby", "happy_pair", "chat", "breed"):
            tags.append("social")

        if trigger == "enraged":
            tags += ["enraged", "aggression", "nearby"]

        if trigger == "hunger":
            tags += ["hunger", "food", "foraging"]

        if trigger == "predator":
            tags += ["predator", "danger"]
            if world.predator and world.predator.active:
                pd = distance(c.x, c.y, world.predator.x, world.predator.y)
                near = pd < PREDATOR_DRIVE_OFF_RANGE
                tags += situation_tags(["predator_near" if near else "predator_far"])

        # Epoch and weather as context tags
        tags.append(f"epoch:{world.epoch.name}")
        tags.append(f"weather:{world.weather}")
        if world.weather != "mild":
            # Plain tags, which the climate templates are scoped on.
            tags += ["weather", "harsh", world.weather]

        # Energy and health state — included as context for BEAR to weigh
        if c.energy < 70:
            tags.append("food")
            tags.append("foraging")
        if c.energy < 40:
            tags.append("hunger")
            tags.append("survival")
        if c.hp < 50:
            tags.append("danger")
            tags.append("survival")

        # Breeding readiness — context for BEAR to retrieve breeding genes
        breed_dist = world.sim_params.get("breed_distance", BREED_DISTANCE)
        breed_happy = world.sim_params.get("breed_happiness", BREED_HAPPINESS)
        if c.can_breed(breed_happy):
            tags.append("breed")
            other, d = self._nearest_other(world)
            if other and d < breed_dist and other.can_breed(breed_happy):
                tags.append("happy_pair")

        # Nearby items (static + spawned food)
        for item in world.items.values():
            if item.active and distance(c.x, c.y, item.x, item.y) < 3.5:
                tags.append(f"{item.type}_nearby")
        if any(distance(c.x, c.y, f.x, f.y) < 3.5 for f in world.food):
            tags.append("food_nearby")

        return Context(tags=tags, domain="evolutionary_ecosystem")

    def build_query(self, world: World, trigger: str) -> str:
        """The text a decision retrieves with: the situation in words, with no
        names and no numbers.

        Quantities are bands, as the context tags band them: a predator at close
        range or near, hungry or starving, energy low. Only categorical facts
        remain otherwise (the trigger, mood, weather, epoch, nearby kinds of
        item), so a situation reads the same each time it recurs.
        """
        c = self.get_creature(world)
        if not c:
            return "What should I do?"
        env_ctx = f" [Epoch: {world.epoch.name}, Weather: {world.weather}]"
        other, _ = self._nearest_other(world)

        if trigger == "greeting" and other:
            return ("I'm meeting another creature for the first time. "
                    f"How do I react given my personality?{env_ctx}")
        if trigger == "happy_pair" and other:
            return ("I'm very happy and another creature nearby is happy too. "
                    f"How do I express this joyful connection?{env_ctx}")
        if trigger == "chat" and other:
            return f"Another creature is hanging out nearby. Make casual conversation.{env_ctx}"
        if trigger == "other_nearby" and other:
            return f"Another creature is nearby. What do I do?{env_ctx}"
        if trigger == "enraged":
            return f"I am enraged. I must challenge the nearest creature. What do I do?{env_ctx}"
        if trigger == "breed" and other:
            return ("I feel a warm social bond with a creature nearby. We are happy "
                    f"together. How do I express this connection?{env_ctx}")
        if trigger == "weather":
            return f"The weather has turned harsh ({world.weather}). How do I get through it?{env_ctx}"
        if trigger == "hunger":
            state = "I'm starving." if c.energy < STARVING_ENERGY else "I'm hungry."
            food_str = (" There is food nearby."
                        if any(distance(c.x, c.y, f.x, f.y) < 3.5 for f in world.food) else "")
            return f"{state}{food_str} How do I get something to eat?{env_ctx}"
        if trigger == "predator":
            near = bool(
                world.predator and world.predator.active
                and distance(c.x, c.y, world.predator.x, world.predator.y) < PREDATOR_DRIVE_OFF_RANGE
            )
            return (f"{PREDATOR_QUERIES[_gene_module.PREDATOR_SITUATION][near]} "
                    f"Do I flee, hide, freeze, or rally others to defend?{env_ctx}")
        kinds = sorted({item.type for item in world.items.values()
                        if item.active and distance(c.x, c.y, item.x, item.y) < 3.5})
        if any(distance(c.x, c.y, f.x, f.y) < 3.5 for f in world.food) and "food" not in kinds:
            kinds.append("food")
        item_str = f" I can see: {', '.join(kinds[:3])}." if kinds else ""
        energy_str = " My energy is getting low." if c.energy < 70 else ""
        return f"I'm feeling {c.mood}.{energy_str}{item_str} What should I do?{env_ctx}"

    def build_speech_prompt(self, world: World, trigger: str) -> str:
        """The language model's prompt for a social reply, with names, distances
        and what the other creature said. Retrieval never sees it."""
        c = self.get_creature(world)
        if not c:
            return "What should I do?"

        other, d = self._nearest_other(world)

        # Include epoch/weather context in queries
        env_ctx = f" [Epoch: {world.epoch.name}, Weather: {world.weather}]"

        if trigger == "greeting" and other:
            other_said = f' They just said: "{other.last_speech}"' if other.last_speech else ""
            return (f"I'm meeting {other.name} for the first time (distance {d:.1f}).{other_said} "
                    f"How do I react given my personality?{env_ctx}")
        elif trigger == "happy_pair" and other:
            return (f"I'm very happy and {other.name} is nearby and happy too. "
                    f"How do I express this joyful connection?{env_ctx}")
        elif trigger == "chat" and other:
            other_said = f' {other.name} just said: "{other.last_speech}"' if other.last_speech else ""
            return (f"{other.name} is hanging out nearby.{other_said} "
                    f"Make casual conversation.{env_ctx}")
        elif trigger == "other_nearby" and other:
            other_said = f' {other.name} said: "{other.last_speech}"' if other.last_speech else ""
            return f"{other.name} is nearby (dist {d:.1f}).{other_said} What do I do?{env_ctx}"
        elif trigger == "enraged":
            return (f"I am ENRAGED (rage={c.rage:.0f}/100). "
                    f"I must challenge the nearest creature. What do I do?{env_ctx}")
        elif trigger == "breed" and other:
            return (f"I feel a warm social bond with {other.name} nearby (distance {d:.1f}). "
                    f"We are happy together. How do I express this connection?{env_ctx}")
        elif trigger == "weather":
            return (f"The weather has turned harsh ({world.weather}). "
                    f"How do I get through it?{env_ctx}")
        elif trigger == "hunger":
            food_str = (" There is food nearby."
                        if any(distance(c.x, c.y, f.x, f.y) < 3.5 for f in world.food) else "")
            return (f"I'm hungry (energy {c.energy:.0f}/100).{food_str} "
                    f"How do I get something to eat?{env_ctx}")
        elif trigger == "predator":
            pd_str = ""
            if world.predator and world.predator.active:
                pd = distance(c.x, c.y, world.predator.x, world.predator.y)
                pd_str = f" (predator at dist {pd:.1f})"
            return (f"A predator is attacking!{pd_str} "
                    f"Do I flee, hide, freeze, or rally others to defend?{env_ctx}")
        else:
            nearby_items = [
                item.type for item in world.items.values()
                if item.active and distance(c.x, c.y, item.x, item.y) < 3.5
            ]
            if any(distance(c.x, c.y, f.x, f.y) < 3.5 for f in world.food):
                nearby_items.append("food")
            item_str = f" I can see: {', '.join(nearby_items[:3])}." if nearby_items else ""
            energy_str = f" Energy: {c.energy:.0f}/100." if c.energy < 70 else ""
            return (f"I'm feeling {c.mood} with happiness {c.happiness:.0f}/100.{energy_str}"
                    f"{item_str} What should I do?{env_ctx}")

    def _get_generic_prompt(self) -> str:
        c = self._last_creature
        if not c:
            return "Act naturally."
        social_ctx = ""
        trigger = self.last_trigger or "idle"
        world_ref = getattr(self, "_world_ref", None)
        if self._social_target and world_ref:
            other = world_ref.creatures.get(self._social_target)
            if other:
                other_speech = other.last_speech or ""
                if trigger == "greeting" or not other_speech:
                    social_ctx = NPC_SOCIAL_GREETING.format(
                        other_name=other.name,
                        other_personality="unknown",
                    )
                else:
                    social_ctx = NPC_SOCIAL_CHAT.format(
                        other_name=other.name,
                        other_speech=other_speech,
                        other_personality="unknown",
                    )
        items_ctx = ""
        if world_ref and hasattr(world_ref, "items"):
            nearby = [
                item.type for item in world_ref.items.values()
                if item.active and distance(c.x, c.y, item.x, item.y) < 3.5
            ]
            if nearby:
                items_ctx = f"Nearby: {', '.join(nearby[:5])}."
        return NPC_GENERIC_PROMPT.format(
            name           = c.name,
            mood           = c.mood,
            happiness      = c.happiness,
            items_context  = items_ctx,
            social_context = social_ctx,
        )

    def get_system_prompt(self, guidance: str, trigger: str = "") -> str:
        c = self._last_creature
        if not c:
            return guidance

        world_ref = getattr(self, "_world_ref", None)

        # Build social context if applicable
        social_ctx = ""
        trigger = self.last_trigger or "idle"
        if self._social_target and world_ref:
            other = world_ref.creatures.get(self._social_target)
            if other:
                other_speech = other.last_speech or ""
                other_personality = other.genes.get("personality", "unknown")[:80]
                if trigger == "happy_pair":
                    social_ctx = NPC_SOCIAL_HAPPY_PAIR.format(other_name=other.name)
                elif trigger == "chat":
                    if other_speech:
                        social_ctx = NPC_SOCIAL_CHAT.format(
                            other_name=other.name,
                            other_speech=other_speech,
                            other_personality=other_personality,
                        )
                    else:
                        social_ctx = NPC_SOCIAL_CHAT_IDLE.format(
                            other_name=other.name,
                            other_personality=other_personality,
                        )
                elif trigger == "greeting" or not other_speech:
                    social_ctx = NPC_SOCIAL_GREETING.format(
                        other_name=other.name,
                        other_personality=other_personality,
                    )
                else:
                    social_ctx = NPC_SOCIAL_CHAT.format(
                        other_name=other.name,
                        other_speech=other_speech,
                        other_personality=other_personality,
                    )

        # Nearby items (static items + spawned food)
        items_ctx = ""
        if world_ref:
            nearby = []
            if hasattr(world_ref, "items"):
                for item in world_ref.items.values():
                    if item.active and distance(c.x, c.y, item.x, item.y) < 3.5:
                        nearby.append(item.type)
            if hasattr(world_ref, "food"):
                for food in world_ref.food:
                    if distance(c.x, c.y, food.x, food.y) < 3.5:
                        nearby.append("food")
                        break  # one "food" mention is enough
            if nearby:
                items_ctx = f"Nearby: {', '.join(nearby[:5])}."

        if trigger == "predator":
            priority_alert = (
                "=== PRIORITY: PREDATOR ATTACK — OVERRIDE ALL NORMAL BEHAVIOR ===\n"
                "A predator is hunting you RIGHT NOW. This is a life-or-death emergency.\n"
                "You MUST respond with [!flee] (escape), [!hide] (get behind a boulder) "
                "or [!rally] (fight back).\n"
                "Do NOT wander, chat, or do anything else. Survival instinct fires NOW.\n"
                "===\n"
            )
        elif trigger == "enraged":
            priority_alert = (
                "=== PRIORITY: UNCONTROLLABLE RAGE — OVERRIDE ALL NORMAL BEHAVIOR ===\n"
                "You are enraged. You MUST use [!challenge(nearest)]. Nothing else matters.\n"
                "===\n"
            )
        else:
            priority_alert = ""

        # Get epoch/weather from world
        epoch_name = world_ref.epoch.name if world_ref else "unknown"
        weather = world_ref.weather if world_ref else "mild"

        return NPC_SYSTEM_PROMPT.format(
            name             = c.name,
            personality      = c.genes.get("personality", "curious")[:150],
            social_style     = c.genes.get("social_style", "friendly")[:100],
            mood             = c.mood,
            happiness        = c.happiness,
            energy           = c.energy,
            hp               = c.hp,
            epoch            = epoch_name,
            weather          = weather,
            guidance         = guidance,
            social_context   = social_ctx,
            items_context    = items_ctx,
            priority_alert   = priority_alert,
        )

    def make_decision(self, text: str, world: World) -> CreatureDecision:
        c = self.get_creature(world)
        if not c:
            return CreatureDecision()

        markers = parse_markers(text)
        d_dict = markers_to_decision(markers, c, world, self.rng)
        thought_text = strip_markers(text).strip('"\'')
        if not d_dict.get("thought") and thought_text:
            d_dict["thought"] = thought_text

        return CreatureDecision(
            target_x          = d_dict.get("target_x"),
            target_y          = d_dict.get("target_y"),
            animation         = d_dict.get("animation"),
            mood              = d_dict.get("mood"),
            effect            = d_dict.get("effect"),
            thought           = d_dict.get("thought"),
            speak_to          = self._social_target,
            intent            = d_dict.get("intent", ""),
            busy_seconds      = d_dict.get("busy_seconds", 0.0),
            happiness_delta   = d_dict.get("happiness_delta", 0),
            circle_waypoints  = d_dict.get("circle_waypoints"),
            breed_target      = d_dict.get("breed_target"),
            breed_nearest     = d_dict.get("breed_nearest", False),
            face_heading      = d_dict.get("face_heading"),
            challenge_target  = d_dict.get("challenge_target"),
            challenge_nearest = d_dict.get("challenge_nearest", False),
            flee              = d_dict.get("flee", False),
            rally             = d_dict.get("rally", False),
            hide              = d_dict.get("hide", False),
            freeze            = d_dict.get("freeze", False),
            cover_id          = d_dict.get("cover_id"),
        )

    def make_fallback_decision(
        self, scored: list[ScoredInstruction], world: World,
    ) -> CreatureDecision:
        if not scored:
            return CreatureDecision(
                target_x = self.rng.uniform(1.0, WORLD_W - 1.0),
                target_y = self.rng.uniform(1.0, WORLD_H - 1.0),
                animation = "walk",
                intent    = "wandering",
            )
        top_text = scored[0].instruction.content
        return self.make_decision(top_text, world)

    def apply_decision(
        self, world: World, decision: CreatureDecision, current_time: float,
    ) -> None:
        c = self.get_creature(world)
        if not c:
            return

        # Always update intent — clears stale rally/flee from previous ticks
        c.intent = decision.intent or "idle"

        if decision.target_x is not None and decision.target_y is not None:
            c.target = {"x": decision.target_x, "y": decision.target_y}
            c.circle_waypoints = []

        if decision.circle_waypoints:
            c.circle_waypoints = decision.circle_waypoints
            c.circle_idx = 0
            c.target = None

        if decision.animation:
            c.animation = decision.animation

        if decision.mood:
            c.mood = decision.mood

        if decision.effect:
            c.effect = decision.effect

        if decision.thought:
            c.thought = decision.thought
            c.last_speech = decision.thought

        c.speak_to = decision.speak_to

        if decision.face_heading is not None:
            c.heading = decision.face_heading


        if decision.busy_seconds > 0:
            c.busy_until = current_time + decision.busy_seconds

        if decision.happiness_delta != 0:
            c.happiness = max(0.0, min(100.0, c.happiness + decision.happiness_delta))

        # Challenge (rabid attack)
        if decision.challenge_nearest or decision.challenge_target:
            if decision.challenge_nearest:
                best, best_d = self._nearest_other(world)
                target_id = best.id if best else None
            else:
                target_id = decision.challenge_target
            if target_id and target_id in world.creatures:
                world.challenge_queue.append((c.id, target_id))
                c.animation = "sprint"
                c.effect    = "sweat"

        # Flee
        if decision.flee and world.predator and world.predator.active:
            dx = c.x - world.predator.x
            dy = c.y - world.predator.y
            dist = math.hypot(dx, dy)
            if dist > 0.1:
                flee_x = max(1.0, min(WORLD_W - 1.0, c.x + dx / dist * 8.0))
                flee_y = max(1.0, min(WORLD_H - 1.0, c.y + dy / dist * 8.0))
                c.target = {"x": flee_x, "y": flee_y}
                c.animation = "sprint"

        # Rally — group up with nearest ally first, then charge predator together
        if decision.rally and world.predator and world.predator.active:
            nearest, nd = self._nearest_other(world)
            if nearest and nd > 3.0:
                # Too far from allies — approach nearest creature first
                c.target    = {"x": nearest.x, "y": nearest.y}
                c.animation = "sprint"
                c.intent    = f"grouping with {nearest.name}"
            else:
                # Grouped up — charge the predator
                c.target    = {"x": world.predator.x, "y": world.predator.y}
                c.animation = "sprint"

        # Hide — remember the boulder. sim.tick keeps it between creature and predator.
        if decision.hide:
            c.cover_id = decision.cover_id

        # Freeze — stop where it is, unless a later marker moved it
        if (decision.freeze and decision.target_x is None and not decision.circle_waypoints
                and not (decision.flee or decision.rally)):
            c.target = None
            c.circle_waypoints = []
            c.animation = "freeze"

        # Breed — BEAR triggered via [!breed(nearest)] or [!breed(id=X)]
        breed_target_id = decision.breed_target
        if decision.breed_nearest:
            best, best_d = self._nearest_other(world)
            if best:
                breed_target_id = best.id
        if breed_target_id and breed_target_id in world.creatures:
            mate = world.creatures[breed_target_id]
            d = distance(c.x, c.y, mate.x, mate.y)
            breed_dist = world.sim_params.get("breed_distance", BREED_DISTANCE)
            breed_happy = world.sim_params.get("breed_happiness", BREED_HAPPINESS)
            breed_cd = world.sim_params.get("breed_cooldown", BREED_COOLDOWN)
            if d <= breed_dist and c.can_breed(breed_happy) and mate.can_breed(breed_happy) and not mate.is_rabid:
                # Close enough — breed, less often the more crowded the world is
                if world.breed_queue and self.rng.random() < density_factor(world):
                    c.breed_cooldown = breed_cd * desire_effect(c)["cooldown"]
                    mate.breed_cooldown = breed_cd * desire_effect(mate)["cooldown"]
                    c.energy -= 15.0
                    mate.energy -= 15.0
                    c.children_count += 1
                    mate.children_count += 1
                    c.effect = "hearts"
                    mate.effect = "hearts"
                    world.breed_queue.put_nowait(("breed", c.id, mate.id))
                    logger.info("BREED %s + %s", c.name, mate.name)
            else:
                # Too far — approach the mate
                c.target = {"x": mate.x, "y": mate.y}
                c.animation = "walk"
                c.intent = f"approaching {mate.name}"


# ---------------------------------------------------------------------------
# BrainEngine — async loop for all creatures
# ---------------------------------------------------------------------------


class BrainEngine:
    def __init__(
        self,
        world: World,
        agents: dict[str, CreatureAgent],
        llm: LLM | None,
        rng: random.Random,
        bear_config: Config,
        tick_interval: float = 0.5,
    ):
        self.world         = world
        self.agents        = agents
        self.llm           = llm
        self.rng           = rng
        self.bear_config   = bear_config
        self.tick_interval = tick_interval
        self.bear_disabled = False
        # Social replies written by the language model. Off, greetings and chats
        # take the same gene-marker path as every other decision.
        self.speech        = True
        self.stats: dict[str, Any] = {"ticks": 0, "llm_calls": 0, "fallbacks": 0}
        self._thought_callbacks: list = []
        self._action_log: list | None = None  # set externally to enable action logging

    def add_thought_callback(self, cb) -> None:
        self._thought_callbacks.append(cb)

    async def run(self) -> None:
        while True:
            try:
                if not self.world.paused:
                    await self._tick_all()
            except Exception as e:
                logger.error("Brain engine error: %s", e, exc_info=True)
            await asyncio.sleep(self.tick_interval)

    async def _tick_all(self) -> None:
        current_time = self.world.t

        pending: list[tuple[str, CreatureAgent, str]] = []
        for agent_id, agent in self.agents.items():
            c = agent.get_creature(self.world)
            if c is None:
                continue
            # Debug: log why creatures aren't getting updates
            if not pending and self.stats["ticks"] % 20 == 0:
                trigger = agent.determine_trigger(self.world)
                needs = agent.needs_update(self.world, trigger)
                busy = agent.is_busy(self.world)
                logger.debug("BRAIN check %s: trigger=%s needs=%s busy=%s last_t=%.1f now=%.1f",
                            c.name, trigger, needs, busy,
                            agent.last_decision_time, current_time)
            if agent.is_busy(self.world):
                continue
            trigger = agent.determine_trigger(self.world)
            if agent.needs_update(self.world, trigger):
                agent._last_creature = c
                pending.append((agent_id, agent, trigger))

        if not pending:
            if self.stats["ticks"] % 50 == 0 and self.agents:
                sample = next(iter(self.agents.values()))
                sc = sample.get_creature(self.world)
                if sc:
                    t = sample.determine_trigger(self.world)
                    logger.info("BRAIN: %d agents, 0 pending. Sample %s: trigger=%s, last_decision=%.1fs ago",
                                len(self.agents), sc.name, t, current_time - sample.last_decision_time)
            return

        logger.info("BRAIN: %d pending (%s)", len(pending),
                    ", ".join(f"{a.get_creature(self.world).name}:{t}" for _, a, t in pending[:3]
                              if a.get_creature(self.world)))

        tasks = [
            self._brain_tick(agent_id, agent, trigger, current_time)
            for agent_id, agent, trigger in pending
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        for (agent_id, agent, trigger), result in zip(pending, results):
            if isinstance(result, Exception):
                logger.error("Brain tick error for %s: %s", agent_id, result)
                continue
            decision, trigger_used = result
            c = self.world.creatures.get(agent_id)
            if c:
                tgt = f"({decision.target_x:.1f},{decision.target_y:.1f})" if decision.target_x is not None else "no"
                logger.info("DECISION %s: trigger=%s intent=%s target=%s pos=(%.1f,%.1f) energy=%.0f",
                            c.name, trigger_used, decision.intent, tgt,
                            c.x, c.y, c.energy)

            agent.apply_decision(self.world, decision, current_time)
            source, agent.last_source = agent.last_source, None
            decided_by, agent.last_decided = agent.last_decided, None
            agent.last_trigger = trigger_used
            agent.last_decision_time = current_time
            self.stats["ticks"] += 1

            # Log slow-path action tags for analysis
            c2 = self.world.creatures.get(agent_id)
            if c2 and self._action_log is not None:
                entry = {
                    "tick":      self.world.tick_count,
                    "epoch":     self.world.epoch.name,
                    "creature":  c2.name,
                    "trigger":   trigger_used,
                    "flee":      decision.flee,
                    "rally":     decision.rally,
                    "mood":      decision.mood,
                    "animation": decision.animation,
                    "intent":    decision.intent,
                    "breed":     decision.breed_nearest or bool(decision.breed_target),
                    # The gene that decided, when its markers did (None when the
                    # language model or a fallback decided).
                    "locus":     (source.metadata or {}).get("gene_category") if source else None,
                    "allele":    allele_id(source.content) if source else None,
                    # The check whose gene decided. It differs from the trigger when
                    # the most urgent check could not act and gave way.
                    "decided_by": decided_by,
                    # Every check asked, its urgency and the gene that answered it,
                    # including checks that lost or gave way.
                    "checks":    agent.last_answers,
                }
                agent.last_answers = {}
                self._action_log.append(entry)

            c = self.world.creatures.get(agent_id)
            if c and c.thought:
                for cb in self._thought_callbacks:
                    try:
                        await cb(agent_id, c.thought)
                    except Exception:
                        pass

    def _show(self, c: Creature, chosen: ScoredInstruction, trigger: str, query: str,
              ranked: list[ScoredInstruction]) -> None:
        """What the client shows of a creature's last retrieval."""
        c.last_retrieval = {
            "text":    chosen.instruction.content,
            "score":   round(float(chosen.final_score), 3),
            "trigger": trigger,
            "query":   query[:80],
            "gene":    (chosen.instruction.metadata or {}).get("gene_category", ""),
            "locus":   chosen.instruction.id,
            "all_genes": [(s.instruction.metadata or {}).get("gene_category", "") for s in ranked],
        }

    async def _brain_tick(
        self,
        agent_id: str,
        agent: CreatureAgent,
        trigger: str,
        current_time: float,
    ) -> tuple[CreatureDecision, str]:
        """Decide for one creature. ``trigger`` is the most urgent check that fired,
        or the general check's own trigger. The decision comes from the checks
        (bear.checks), so a check whose answers cannot be carried out gives way to
        the next. Returns the decision and ``trigger``, which sets the creature's
        re-decision cadence. ``agent.last_decided`` names the check that decided."""
        agent._world_ref = self.world
        agent.last_decided = None

        ctx   = agent.build_context(self.world, trigger)
        query = agent.build_speech_prompt(self.world, trigger)

        if trigger == "greeting" and agent._social_target:
            agent._greeted[agent._social_target] = current_time

        c = self.world.creatures.get(agent_id)
        if self.bear_disabled or self.world.bear_disabled:
            if c:
                c.last_retrieval = {
                    "text":    "(BEAR disabled — no retrieval)",
                    "score":   0.0,
                    "trigger": trigger,
                    "query":   query[:80],
                }
            if self.llm:
                try:
                    resp = await self.llm.generate(
                        system=agent._get_generic_prompt(), user=query,
                        temperature=0.80, max_tokens=150,
                    )
                    self.stats["llm_calls"] += 1
                    agent._social_target = None
                    return agent.make_decision(resp.content, self.world), trigger
                except Exception as e:
                    logger.warning("LLM error for %s: %s — using fallback", agent_id, e)
            agent._social_target = None
            return agent.make_fallback_decision([], self.world), trigger

        if c is None:
            return agent.make_fallback_decision([], self.world), trigger
        other, d = agent._nearest_other(self.world)
        state = CheckState(agent, c, self.world, other, d,
                           trigger=trigger if trigger_check(trigger) == "general" else "idle")

        # Social triggers need the language model to write speech, guided by the
        # general check's answers. Every other decision comes from gene markers.
        if trigger in ("greeting", "chat") and self.speech and self.llm:
            scored = CREATURE_CHECKS.candidates(agent.retriever, state, CREATURE_CHECKS.general)[:DECISION_TOP_K]
            if scored:
                self._show(c, scored[0], trigger, query, scored)
            guidance_parts = []
            seen_cats = set()
            for s in scored:
                cat = (s.instruction.metadata or {}).get("gene_category", "unknown")
                if cat not in seen_cats:
                    seen_cats.add(cat)
                    prompt = (s.instruction.metadata or {}).get("prompt", s.instruction.content)
                    guidance_parts.append(f"[{cat}] {prompt}")
            guidance = "\n".join(guidance_parts)
            item_retriever = _get_item_retriever(self.bear_config, getattr(agent.retriever, "_embedder", None))
            item_scored = item_retriever.retrieve(query=query, context=ctx, top_k=1, threshold=0.15)
            if item_scored:
                guidance = f"{guidance}\n\nItem directive: {item_scored[0].instruction.content}"
            try:
                resp = await self.llm.generate(
                    system=agent.get_system_prompt(guidance, trigger=trigger),
                    user=query, temperature=0.80, max_tokens=150,
                )
                logger.debug("LLM raw [%s] trigger=%s: %s", agent_id, trigger, resp.content)
                decision = agent.make_decision(resp.content, self.world)
                self.stats["llm_calls"] += 1
                agent._social_target = None
                agent.last_decided = "speech"
                return decision, trigger
            except Exception as e:
                logger.warning("LLM error for %s: %s — using fallback", agent_id, e)

        # Gene markers decide.
        self.stats["fallbacks"] += 1
        agent._social_target = None
        if trigger == "enraged":
            ranked = CREATURE_CHECKS.candidates(agent.retriever, state, RAGE_CHECK)
            for s in ranked:
                decision = resolve(s.instruction, state)
                if decision is not None:
                    agent.last_source, agent.last_decided = s.instruction, "enraged"
                    self._show(c, s, trigger, query, ranked)
                    return decision, trigger
            return agent.make_fallback_decision([], self.world), trigger

        outcome = CREATURE_CHECKS.decide(agent.retriever, state, resolve,
                                         answer_all=self._action_log is not None)
        if self._action_log is not None:
            agent.last_answers = {name: answer_record(a, state.queries.get(name))
                                  for name, a in outcome.answers.items()}
        if outcome.decision is None:
            logger.debug("BEAR [%s] trigger=%s: no check could act (tags=%s, query=%s)",
                         agent_id, trigger, ctx.tags, query[:80])
            return agent.make_fallback_decision([], self.world), trigger
        winner = outcome.answers[outcome.check]
        agent.last_source, agent.last_decided = outcome.instruction, outcome.check
        self._show(c, winner.chosen, trigger, query, winner.candidates)
        logger.debug("BEAR [%s] trigger=%s decided by %s: %s", agent_id, trigger, outcome.check,
                     (outcome.instruction.metadata or {}).get("gene_category", "?"))
        return outcome.decision, trigger



# ---------------------------------------------------------------------------
# Expression mode and the common-garden assay
# ---------------------------------------------------------------------------

EXPRESSION_MODES = ("situational", "fixed")
FIXED_QUERY = "What should I do?"


def resolve_expression_mode(environ) -> str:
    """BEAR_EXPRESSION: ``situational`` (the default) or ``fixed``."""
    mode = (environ.get("BEAR_EXPRESSION") or "situational").strip().lower()
    if mode not in EXPRESSION_MODES:
        raise ValueError(f"BEAR_EXPRESSION must be one of {EXPRESSION_MODES}, got {mode!r}")
    return mode


EXPRESSION_MODE = resolve_expression_mode(os.environ)


def retrieval_inputs(agent: "CreatureAgent", world: World, trigger: str) -> tuple[Context, str]:
    """The context and query a decision retrieves with.

    Under ``fixed`` expression (H2), one neutral query and tag set whatever the
    situation, so within each check a creature expresses the same gene
    everywhere. The checks themselves still apply, or a creature could never
    breed or eat. The language model's social replies still see the situation in
    their own prompt.
    """
    if EXPRESSION_MODE == "fixed":
        # Every template of the check is eligible, whatever its gate, and none is
        # favored by the situation.
        check = trigger_check(trigger)
        corpus = agent.retriever.corpus if agent.retriever is not None else []
        gates = sorted({t for inst in corpus if check in CREATURE_CHECKS.answers_of(inst)
                        for t in inst.scope.required_tags})
        return Context(tags=["general", *gates], domain="evolutionary_ecosystem"), FIXED_QUERY
    return agent.build_context(world, trigger), agent.build_query(world, trigger)


# ---------------------------------------------------------------------------
# The regular checks, on bear.checks (design/checks.md)
# ---------------------------------------------------------------------------

DECISION_TOP_K = 5          # how many of the general check's answers guide speech
DECISION_THRESHOLD = 0.1

# Each check, and the trigger name it makes decisions under.
CHECK_TRIGGER = {"danger": "predator", "weather": "weather", "hunger": "hunger", "breeding": "breed"}
_TRIGGER_CHECK = {**{t: k for k, t in CHECK_TRIGGER.items()}, "enraged": "enraged"}


def trigger_check(trigger: str) -> str:
    """The check a trigger decides for. Social and idle triggers are the general check."""
    return _TRIGGER_CHECK.get(trigger, "general")


@dataclass
class CheckState:
    """What a creature's checks see. ``agent`` is None when they only sense."""
    agent: "CreatureAgent | None"
    creature: Creature
    world: World
    other: Creature | None = None
    distance: float = float("inf")
    trigger: str = "idle"       # the general check's own trigger: idle, greeting or chat
    queries: dict = field(default_factory=dict)   # check name -> the query it asked


def _sense_danger(s: CheckState) -> float | None:
    """The predator within ``danger_range``: 1 within drive-off range, falling to
    ``urgency_danger_far`` at the edge."""
    pred, p = s.world.predator, s.world.sim_params
    if pred is None or not pred.active:
        return None
    pd = distance(s.creature.x, s.creature.y, pred.x, pred.y)
    far = p.get("danger_range", DANGER_RANGE)
    if pd >= far:
        return None
    near = PREDATOR_DRIVE_OFF_RANGE
    low = p.get("urgency_danger_far", 0.3)
    return 1.0 if pd <= near else 1.0 - (1.0 - low) * (pd - near) / (far - near)


def _sense_weather(s: CheckState) -> float | None:
    """Harsh weather with the creature unsheltered, by weather type."""
    if s.world.weather == "mild" or is_sheltered(s.creature, s.world):
        return None
    return s.world.sim_params.get(f"urgency_{s.world.weather}", 0.5)


def _sense_hunger(s: CheckState) -> float | None:
    """Energy below ``hunger_threshold``: 0 there, rising to 1 at none."""
    threshold = s.world.sim_params.get("hunger_threshold", HUNGER_THRESHOLD)
    energy = s.creature.energy
    return (threshold - energy) / threshold if energy < threshold else None


def _sense_breeding(s: CheckState) -> float | None:
    """Ready to breed, with a ready partner within breed distance. That is the
    breed handler's own test, less its random density draw."""
    p, other = s.world.sim_params, s.other
    happy = p.get("breed_happiness", BREED_HAPPINESS)
    if (other is not None and s.distance < p.get("breed_distance", BREED_DISTANCE)
            and s.creature.can_breed(happy) and other.can_breed(happy) and not other.is_rabid):
        return p.get("urgency_breeding", 0.4)
    return None


def _asking(trigger: str):
    """A check's question: the context and query a decision under ``trigger`` uses."""
    def ask(s: CheckState) -> tuple[str, Context]:
        ctx, query = retrieval_inputs(s.agent, s.world, trigger)
        s.queries[trigger_check(trigger)] = query
        return query, ctx
    return ask


def _ask_general(s: CheckState) -> tuple[str, Context]:
    ctx, query = retrieval_inputs(s.agent, s.world, s.trigger)
    s.queries["general"] = query
    return query, ctx


def _answers(instruction: Instruction) -> set[str]:
    """The checks a gene's template answers: those its conditions name, or the
    general check. The territorial rage template answers only rabies."""
    if (instruction.metadata or {}).get("rage"):
        return {"enraged"}
    return set(conditions(instruction.content, (*CHECKS, "general"))) or {"general"}


def is_actionable(instruction: Instruction) -> bool:
    """Whether an instruction can decide at all: a gene's template whose decision
    text carries a behavioral marker. A bred child's persona, which is just its
    name, cannot, and neither can a gene that acts on nothing."""
    return bool((instruction.metadata or {}).get("gene_category")) and bool(behavioral_markers(instruction))


CREATURE_CHECKS: Checks[CheckState] = Checks(
    [Check("danger", _sense_danger, _asking("predator")),
     Check("weather", _sense_weather, _asking("weather")),
     Check("hunger", _sense_hunger, _asking("hunger")),
     Check("breeding", _sense_breeding, _asking("breed"))],
    general=Check("general", lambda s: 0.0, _ask_general),
    answers=_answers, actionable=is_actionable, threshold=DECISION_THRESHOLD,
)
# Rabies is a disease, outside the checks: the rage template decides.
RAGE_CHECK: Check[CheckState] = Check("enraged", lambda s: None, _asking("enraged"))
CHECK_BY_NAME = {c.name: c for c in (*CREATURE_CHECKS.checks, CREATURE_CHECKS.general, RAGE_CHECK)}


def check_urgencies(c: Creature, world: World, other: Creature | None, d: float) -> dict[str, float]:
    """The checks that fire for ``c`` now, most urgent first, with their urgencies.
    Every threshold and urgency is a ``sim_params`` entry."""
    return {check.name: u for check, u in CREATURE_CHECKS.fired(CheckState(None, c, world, other, d))}


def can_carry_out(decision: CreatureDecision, world: World) -> bool:
    """Whether a decision does something now: moves somewhere, flees or rallies
    while a predator is active, freezes, breeds, challenges or rolls. An approach
    with nothing to approach, a hide with no boulder, or a flee or rally with no
    predator, does not. A flee or rally with no predator used to win its check,
    switch the creature to sprinting where it stood, and double its energy use."""
    predator = bool(world.predator and world.predator.active)
    return (decision.target_x is not None or bool(decision.circle_waypoints)
            or (predator and (decision.flee or decision.rally))
            or decision.freeze or decision.breed_nearest
            or decision.breed_target is not None or decision.challenge_nearest
            or decision.challenge_target is not None or decision.animation == "roll")


def resolve(instruction: Instruction, state: CheckState) -> CreatureDecision | None:
    """The decision ``instruction``'s markers would make for ``state``'s creature,
    or None if it cannot be carried out now."""
    decision = state.agent.make_decision(decision_text(instruction), state.world)
    return decision if can_carry_out(decision, state.world) else None


def answer_record(answer: CheckAnswer, query: str | None = None) -> dict:
    """A check's answer as the action log keeps it: its urgency, whether it
    decided, the locus, allele and markers of what it chose, how many candidates
    it refused, and a short hash of the query it asked. The hash lets a log count
    distinct queries and their repeats without storing their text."""
    inst = answer.chosen.instruction if answer.chosen is not None else None
    return {"urgency": round(answer.urgency, 3), "decided": answer.decided,
            "locus": (inst.metadata or {}).get("gene_category") if inst else None,
            "allele": allele_id(inst.content) if inst else None,
            "markers": behavioral_markers(inst), "refused": len(answer.refused),
            "query": allele_id(query) if query else None}


# The predator's two situations as the danger check asks about them, by
# gene_engine.PREDATOR_SITUATION and whether the predator is near (closer than
# PREDATOR_DRIVE_OFF_RANGE). Each is followed by the same question. Since 0.6.2
# they say how far away the predator is. In 0.6.1 the far one said "near".
PREDATOR_QUERIES = {
    "current": {True: "A predator is attacking, right beside me.",
                False: "A predator is approaching, still some distance away."},
    "0.6.1": {True: "A predator is attacking at close range!",
              False: "A predator is attacking near!"},
}

ASSAY_SITUATIONS = ("predator_near", "predator_far", "cold", "storm", "hungry", "breed_ready", "idle")

# Whether the common-garden assay resets health. "reset" (the default since 26 Nov
# 2026) assays every creature at full health. "keep" assays it at the health it
# has, as the ALife runs did, so a creature logged below
# half health was assayed with two more tags in its situation.
ASSAY_HEALTHS = ("reset", "keep")
ASSAY_HEALTH = "reset"


def configure_assay_health(mode: str) -> None:
    """Set whether the assay resets health. Call once at startup."""
    global ASSAY_HEALTH
    if mode not in ASSAY_HEALTHS:
        raise ValueError(f"the assay health must be one of {ASSAY_HEALTHS}, got {mode!r}")
    ASSAY_HEALTH = mode


def _assay_world(creature: Creature, situation: str) -> tuple[World, Creature, str]:
    """A scratch world holding a copy of ``creature`` in one fixed situation."""
    from .sim import Predator
    w = World()
    # The common garden's resources, far enough away to add no "nearby" context,
    # so that an approach or a hide can be carried out in every situation.
    w.items["tree_assay"] = WorldItem(id="tree_assay", type="tree", x=1.0, y=1.0)
    w.items["rock_assay"] = WorldItem(id="rock_assay", type="rock", x=WORLD_W - 1.0, y=1.0)
    w.food.append(FoodItem(x=1.0, y=WORLD_H - 1.0))
    # Health is reset with the rest. Below half health a creature has two more
    # tags in its situation, so an assay that kept it scored the same genome
    # differently by how hurt the creature was when logged (0.31% of the
    # decisions in the ALife runs). Full health is the field's
    # default, since health only falls in the simulation. ASSAY_HEALTH "keep"
    # restores the old assay.
    health = ({} if ASSAY_HEALTH == "keep"
              else {"hp": type(creature).__dataclass_fields__["hp"].default})
    c = dataclasses.replace(
        creature, x=WORLD_W / 2, y=WORLD_H / 2, intent="idle", target=None, mood="neutral",
        happiness=70.0, energy=90.0, breed_cooldown=0.0, is_rabid=False, rage=0.0,
        **health,
    )
    w.creatures[c.id] = c
    trigger = "idle"
    if situation in ("predator_near", "predator_far"):
        gap = 2.0 if situation == "predator_near" else 6.0
        w.predator = Predator(x=c.x + gap, y=c.y, active=True)
        trigger = "predator"
    elif situation in ("cold", "storm"):
        w.weather = situation
        trigger = "weather"
    elif situation == "hungry":
        c.energy = 30.0
        trigger = "hunger"
    elif situation == "breed_ready":
        mate = dataclasses.replace(c, id=f"{c.id}-mate", name="Mate", x=c.x + 1.0)
        w.creatures[mate.id] = mate
        trigger = "breed"
    return w, c, trigger


def assay_decisions(creature: Creature) -> dict[str, Instruction | None]:
    """The instruction ``creature`` would decide from in each of ``ASSAY_SITUATIONS``,
    or None where nothing is retrieved.

    Made the way the simulator decides, through the checks that fire in each
    situation and resolution down their rankings, but without the language
    model. The instruction's metadata says which locus and which allele
    decided, which the cross harness needs.
    """
    if creature.retriever is None:
        return {}
    out: dict[str, Instruction | None] = {}
    for situation in ASSAY_SITUATIONS:
        world, c, _ = _assay_world(creature, situation)
        agent = CreatureAgent(c.id, creature.retriever, None, random.Random(0))
        other, d = agent._nearest_other(world)
        outcome = CREATURE_CHECKS.decide(creature.retriever, CheckState(agent, c, world, other, d), resolve)
        out[situation] = outcome.instruction
    return out


def behavioral_markers(instruction: Instruction | None) -> list[str]:
    """The markers a decision made from ``instruction`` acts on (``decision_text``),
    leaving out mood, effect and thought."""
    if instruction is None:
        return []
    return [m.group(0) for m in MARKER_RE.finditer(decision_text(instruction))
            if m.group(1) not in NON_BEHAVIORAL_MARKERS]


def common_garden_assay(creature: Creature) -> dict[str, list[str]]:
    """What ``creature`` would do in each fixed situation.

    For each of ``ASSAY_SITUATIONS``, the behavioral markers of the decision the
    simulator would make there (``assay_decisions``). Every creature is tested
    under the same conditions, so the result is its phenotype independent of
    where it happened to live.
    """
    return {situation: behavioral_markers(inst)
            for situation, inst in assay_decisions(creature).items()}


# sim.creature_record logs the assay through this hook, since sim cannot import brain.
_sim_module.ASSAY = common_garden_assay
