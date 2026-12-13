# Evolutionary Ecosystem — Implementation Specification

## Overview

Create a new demo at `examples/evolutionary_ecosystem/` that merges **Creature Ecosystem** (3D interactive, LLM-driven dialogue, action markers) with **Spatial Evolution** (score-based continuous decisions, epochs, energy/metabolism). The key innovation is a **dual-pathway decision system**:

- **Fast path**: BEAR similarity scores drive continuous movement decisions every physics tick (no LLM call)
- **Slow path**: LLM generates dialogue and complex interactions on trigger events (existing creature ecosystem pattern)

## Source Code Locations

- Creature Ecosystem: `examples/creature_ecosystem/`
- Spatial Evolution: `examples/spatial_evolution/`
- BEAR framework: `bear/`

Read ALL files in both demos thoroughly before starting implementation.

## File Structure

```
examples/evolutionary_ecosystem/
  run.py                    # Entry point (copy from creature_ecosystem/run.py, adjust imports)
  requirements.txt          # Same as creature_ecosystem
  server/
    __init__.py
    app.py                  # FastAPI server + WebSocket + lifespan
    sim.py                  # World, Creature, physics tick
    brain.py                # Dual-path BrainEngine (slow path = LLM triggers)
    gene_engine.py          # Merged gene engine (8 categories, stats, behavior profile)
    epochs.py               # Epoch + weather system
    stats.py                # Population statistics tracker
  client/
    index.html              # Three.js 3D UI (based on creature_ecosystem)
    main.js                 # 3D renderer + epoch/stats panels
    style.css               # Styling
```

## Implementation Details by File

### 1. `server/gene_engine.py` — Merged Gene Engine

**Start from**: creature ecosystem's `server/gene_engine.py`

**8 Gene Categories** (union of both systems):
- `personality` — NPC character, maps to body color (from creature)
- `social_style` — social behavior, maps to head color (from creature)
- `reaction_pattern` — stimulus response, maps to tail color (from creature)
- `movement_style` — locomotion, maps to limb color + skills (from creature)
- `foraging` — food finding strategy (from spatial)
- `predator_defense` — predator response strategy (from spatial)
- `climate_survival` — weather resistance (from spatial)
- `territorial` — territory behavior (from spatial)

**Keep from creature ecosystem**:
- `AppearanceParams` dataclass and `extract_appearance()` for 3D rendering
- `SkillSet` and `extract_skills()` for movement abilities
- Color probe constants (`PERSONALITY_COLOR_PROBES`, etc.)
- LLM prompts (`_INIT_PROMPT`, `_BLEND_PROMPT`, `_MUTATE_PROMPT`, `_DRIFT_PROMPT`, `_NAME_PROMPT`) — extend to cover 8 categories
- `_clean()`, `_is_valid()`, `_parse_gene_dict()` helpers

**Add from spatial evolution**:
- `EntityStats` dataclass with fields: speed, damage, defense, food_finding, climate_resist, aggression, sociability, exploration_drive, attractiveness, breed_drive
- `STAT_PROBES` dict for extracting numeric stats via embedding similarity
- `extract_stats(genes, embedder)` function
- `BehaviorProfile` with 7 situations: food_seeking, combat, breeding, survival, social, territory, exploration
- `SituationResult` dataclass with strength, gene_category, gene_text, similarity
- `compute_behavior_profile(corpus, config)` — queries BEAR retrieval against 7 canonical situations, normalizes raw scores (0.55-0.75 → 0.05-1.0)

**Corpus building**: Extend `_CORPUS_TEMPLATES` to cover all 8 categories. The 4 creature categories keep their existing 5-6 templates each. Add 2-3 templates per new category:
- foraging: `[food, hunger, survival]` tags
- predator_defense: `[predator, threat, defense]` tags
- climate_survival: `[weather, climate, survival]` tags
- territorial: `[territory, intruder, combat]` tags

**Breeding**: Use `bear.evolution.breed()` with `BreedingConfig(locus_key="gene_category")` for locus-based crossover — each gene category is a locus, and the offspring inherits one parent's version per locus (no gene loss). LLM blending is applied after crossover to blend gene text when the same category exists in both parents.

### 2. `server/epochs.py` — Epoch and Weather System (NEW)

**Extract from**: spatial evolution's `simulation.py`

```python
@dataclass
class Epoch:
    name: str           # e.g. "abundance", "ice_age", "predator_bloom", "famine", "expansion"
    food_multiplier: float   # affects food spawn rate
    weather_severity: float  # affects weather damage
    aggression_bonus: float  # added to combat probability checks
    description: str

EPOCHS = [
    Epoch("abundance", 1.5, 0.3, 0.0, "Plentiful food, mild weather"),
    Epoch("ice_age", 0.5, 1.5, 0.1, "Harsh cold, scarce food"),
    Epoch("predator_bloom", 1.0, 0.5, 0.3, "Increased aggression across population"),
    Epoch("expansion", 1.2, 0.5, 0.0, "Good conditions for exploration and breeding"),
    Epoch("famine", 0.3, 1.0, 0.2, "Severe food shortage"),
]

WEATHER_TYPES = ["mild", "storm", "heat", "cold"]
```

Constants: `EPOCH_DURATION_TICKS = 3000`, `WEATHER_CHANGE_INTERVAL = 500`, `WEATHER_DAMAGE = 0.5`

### 3. `server/sim.py` — World State and Physics

**Start from**: creature ecosystem's `server/sim.py`

**Creature dataclass changes** — add fields from spatial:
- `hp: float = 100.0` (can alias existing `vitality`)
- `energy: float = 100.0`
- `stats: EntityStats | None = None`
- `behavior_profile: BehaviorProfile | None = None`
- `kills: int = 0`
- `children_count: int = 0`
- Keep ALL existing creature ecosystem fields (happiness, mood, animation, effect, thought, intent, corpus, genes, appearance, skills, etc.)

**World dataclass changes** — add:
- `epoch: Epoch` (current epoch)
- `epoch_index: int = 0`
- `epoch_timer: int = 0`
- `weather: str = "mild"`
- `weather_timer: int = 0`
- `food: list` (food items on the ground)
- `total_births: int = 0`
- `total_deaths: int = 0`

**New tick phases** (add to existing tick loop):
- `_metabolism()`: energy drain per tick (~0.02/tick), starvation damage when energy <= 0
- `_spawn_food()`: spawn food items modulated by `epoch.food_multiplier`
- `_weather_tick()`: cycle weather types, apply HP damage based on `epoch.weather_severity`
- `_epoch_check()`: advance epoch after `EPOCH_DURATION_TICKS`

**Fast-path movement** — new `_fast_path_move(creature)`:
This replaces random idle drift. For each creature WITHOUT an active LLM-assigned target:
```
movement_vector = (0, 0)
b = creature.behavior_profile

# Food seeking (when hungry)
if creature.energy < 60 and nearest_food:
    hunger_factor = (60 - creature.energy) / 60
    food_dir = direction_to(creature, nearest_food)
    movement_vector += food_dir * creature.stats.speed * 0.5 * hunger_factor * b.strength("food_seeking")

# Exploration (random wander)
movement_vector += random_direction() * creature.stats.speed * 0.2 * b.strength("exploration")

# Combat approach (if aggressive enough)
if b.strength("combat") > 0.3 and nearest_other:
    combat_dir = direction_to(creature, nearest_other)
    movement_vector += combat_dir * creature.stats.speed * 0.3 * b.strength("combat")

# Breeding seek (if ready)
if creature.can_breed() and b.strength("breeding") > 0.25 and nearest_mate:
    mate_dir = direction_to(creature, nearest_mate)
    movement_vector += mate_dir * creature.stats.speed * 0.4 * b.strength("breeding")

# Social grouping
if b.strength("social") > 0.35 and group_center:
    social_dir = direction_to(creature, group_center)
    movement_vector += social_dir * creature.stats.speed * 0.2 * b.strength("social")

# Apply
creature.vx, creature.vy = normalize_and_scale(movement_vector)
```

**Fight probability** (when creatures are in range):
```
combat_str = creature.behavior_profile.strength("combat") + world.epoch.aggression_bonus
attack = random() < (combat_str ** 2 * 0.5)
```

**Breed probability** (when creatures are in range):
```
avg_drive = (a.behavior_profile.strength("breeding") + b.behavior_profile.strength("breeding")) / 2
breed = random() < (avg_drive * avg_attractiveness)
```

**LLM target override**: When `creature.target_x`/`creature.target_y` is set by the slow-path brain, the fast-path defers to it (move toward target). When target is reached or cleared, fast-path resumes.

### 4. `server/brain.py` — Dual-Path Brain Engine

**Start from**: creature ecosystem's `server/brain.py`

**Keep all existing slow-path logic**:
- `CreatureAgent` class with `determine_trigger()`, `build_context()`, `build_query()`, `build_system_prompt()`
- Trigger types: idle, greeting, other_nearby, happy_pair, enraged, predator
- `BrainEngine` class with `run()` loop, `_tick()`, `_process_decision()`
- LLM decision parsing with action markers
- All marker types: `[!approach]`, `[!flee]`, `[!wander]`, `[!challenge]`, `[!rally]`, `[!mood]`, `[!animation]`, `[!effect]`, `[!happiness]`, `[!speed]`, `[!sneak]`

**Modifications**:
- `build_context()`: add epoch and weather as context tags (e.g., `tags.append(f"epoch:{world.epoch.name}")`, `tags.append(f"weather:{world.weather}")`)
- `build_system_prompt()`: mention creature's energy and HP state
- `build_query()`: include epoch/weather context in the query text

### 5. `server/stats.py` — Population Statistics (NEW)

```python
@dataclass
class PopulationStats:
    tick: int
    population: int
    avg_generation: float
    max_generation: int
    total_births: int
    total_deaths: int
    avg_stats: dict[str, float]       # avg EntityStats fields
    avg_behavior: dict[str, float]    # avg BehaviorProfile strengths
    epoch: str
    weather: str

class PopulationTracker:
    def __init__(self, history_length: int = 500):
        self.history: list[PopulationStats] = []

    def update(self, world: World) -> PopulationStats:
        # Compute averages across living creatures
        # Append to history (keep last history_length entries)
        # Return current stats
```

### 6. `server/app.py` — FastAPI Server

**Start from**: creature ecosystem's `server/app.py`

**Changes**:
- `_populate()`: also call `extract_stats()` and `compute_behavior_profile()` per creature
- Simulation loop: add `_spawn_food()`, `_weather_tick()`, `_epoch_check()` calls
- WebSocket broadcast: include epoch, weather, food positions, population stats
- Add WebSocket message types: `select` (entity detail), `deselect`
- Birth processing: compute stats and behavior profile for newborns
- Keep ALL existing functionality: creature factory, breeding dispatch, BEAR toggle, poke, pause/resume/speed, item spawning, predator raids

### 7. `client/index.html` — Frontend

**Start from**: creature ecosystem's `client/index.html`

**Add**:
- Epoch/weather badge in header area (show current epoch name + weather type)
- Population statistics panel (population count, avg generation, birth/death counts)
- Population behavior profile display (bar chart of avg BEAR strengths across 7 situations)
- Energy/HP bars on creature info cards
- Food items rendered as small green dots/spheres on ground plane

**Keep ALL existing**:
- Three.js 3D scene with creature rendering
- Creature cards with thought bubbles
- BEAR trace panel
- Conversation log
- Behavior profile per creature
- Family tree display
- BEAR toggle, poke button, speed controls
- Divergence panel

### 8. `run.py` — Entry Point

Copy from creature ecosystem's `run.py`, change imports to point to `evolutionary_ecosystem.server.app`.

## Key Design Principles

1. **Fast path lives in sim.py**: Behavior profile scores are pre-computed at creature creation. Movement modulation happens in the physics tick — no async, no LLM.

2. **Slow path overrides fast path**: When BrainEngine sets a target (from LLM decision), fast-path defers until target is reached. Then fast-path resumes.

3. **Energy + Happiness coexist**: Energy drives survival behavior (fast path — food seeking, flee). Happiness drives social behavior (slow path — dialogue tone, greeting style). Both are meaningful.

4. **Epochs modulate both paths**: Fast path via food_multiplier, weather_severity, aggression_bonus. Slow path via BEAR context tags that shift which instructions are retrieved.

5. **All 8 gene categories matter**: 4 NPC genes (personality, social, reaction, movement) → appearance, skills, dialogue. 4 survival genes (foraging, predator_defense, climate, territorial) → fast-path movement, stats.

## Genetics Modes

The simulation supports two ploidy modes via `BreedRequest.ploidy` and a registry built by `_make_locus_registry()` in `gene_engine.py`. The locus-based and splice recombination paths run through `bear.evolution.breed()`; the blend path is LLM-mediated and does not carry diploid genotype.

### `haploid`

One allele per locus per creature. `bear.evolution.breed()` picks one parent's allele per locus (uniform 50/50). Mutations apply to that single allele. This is the default and matches classic GA-style crossover.

### `diploid_dominant` and `diploid_codominant` (functionally equivalent — score-driven)

Each creature carries two alleles per locus (`allele:"a"` from parent A's gamete, `allele:"b"` from parent B's gamete). Inheritance follows Mendelian segregation, handled inside `bear.evolution.breed()`:

1. **Meiosis**: each parent's diploid corpus contributes a gamete by random allele draw per locus (`_meiotic_gamete()` in bear).
2. **Fertilisation**: bear pairs the two gametes into a diploid child, with allele "a" from parent A's draw and allele "b" from parent B's draw.
3. **Expression** — score-driven: `express()` reads each allele's `metadata["dominance"]` (a float, default 1.0) and emits the allele(s) tied at the maximum score. Heterozygotes with distinct scores produce a single winner (classical Mendelian dominance, recessive hidden); deliberately tied scores produce both expressed (codominance — e.g., AB blood type modeled by giving both alleles equal scores).

The `diploid_dominant` and `diploid_codominant` enum values are now functionally equivalent under this score-driven rule. `diploid_codominant` is retained as a backward-compat alias.

### Per-allele dominance score assignment

Set in `gene_engine.py`:

- **Founder NPCs** (gen-0): `dominance ~ Uniform(0, 1)` per (creature, gene_category). Founders span the dominance hierarchy realistically — half are dominant-leaning, half recessive-leaning.
- **Point mutations** (`mutate_gene`): `dominance ~ Beta(1, 4)` (mean ~0.20, recessive-biased). Most novel point mutations enter the gene pool as recessive carriers — biologically realistic since most loss-of-function mutations are recessive (Hardy-Weinberg masking).
- **Spontaneous mutations** (`spontaneous_gene`, formerly `drift_gene`): `dominance ~ Beta(1, 6)` (mean ~0.14, strongly recessive-biased). Wholly novel content that's never been in any parent.
- **Inherited alleles**: dominance score carries through metadata copy.

### Codominant expression (when scores tie)

When two alleles tie at the max score and have *different* content, both emit. The `express()` CODOMINANT/DOMINANT branch dedupes by `(content, situation_idx)` so homozygous-identical content collapses to one set of template instructions; heterozygous distinct content surfaces both.

LLM-blending of co-expressed alleles is opt-in via `blend_fn` and **not recommended** for content with action markers (`[!flee]`, `[!mood(happy)]`) — LLM blending often destroys structured content. Default behavior preserves allele text verbatim and lets retrieval pick the better-matching allele per situation.

## Marker Modes

`BEAR_MARKER_MODE` selects how `mutate_gene`, `blend_gene` and
`spontaneous_gene` treat action markers. See `design/marker-expression.md` in
the repo root.

| Mode | Behavior |
|---|---|
| `conserve` (default) | Free words, fixed markers. The model rewrites the prose with markers stripped, and each distinct marker the parents carried goes back at the clause that fits it best (`bear.marker_code.place_markers`). None is lost, none is gained. Needs `configure_marker_placement(embedder)`, which `server/app.py` calls at startup. |
| `interpret` | Strip markers, rewrite, then express markers from what the new text means, using `ECOSYSTEM_MARKER_CODE`. |
| `free` | Unprotected paraphrase. `BEAR_PRESERVE_MARKERS=0` also selects it. |

Interpret mode needs an interpreter, which `server/app.py` builds at startup with
`build_marker_interpreter`:

- `BEAR_MARKER_INTERPRETER` is `embedding` (the default), `entailment` or `llm`.
- `BEAR_MARKER_RADIUS` is the cosine radius. The embedding interpreter requires
  it. Calibrate it with `analysis/calibrate_marker_code.py`.
- `BEAR_MARKER_THRESHOLD` is the entailment probability, 0.5 by default, and
  `BEAR_MARKER_NLI_MODEL` names the cross-encoder. `gene_engine` runs offline, so
  download the model once beforehand.
- `BEAR_MARKER_SCRAMBLE`, set to an integer seed, shuffles the code. That is the
  scramble control.

Only gene-borne markers are affected. Most markers here come from the category
templates in `_CORPUS_TEMPLATES`, which wrap each gene and supply fixed markers
per situation whatever the gene says. Of the 88 gene bank genes, 29 carry their
own markers, including every `predator_defense` gene (flee, rally, challenge)
and every `mating` gene.

## Genes that decide behavior

**Gene markers first.** When a decision is made from a retrieved gene,
`brain.decision_text` uses the gene's own text if it carries a behavioral marker,
and its situation template only if it does not. Mood, effect and thought markers
do not count as behavior. So a rally gene rallies and a flee gene flees, wherever
the predator is. The templates' markers are a default for marker-free genes.

**The predator's two situations.** The danger check asks about the predator in
one of two situations. Near means an active predator closer than
`PREDATOR_DRIVE_OFF_RANGE` (3 units). Far is any greater distance at which the
check fires (`danger_range`, 8 units by default). Near asks "A predator is
attacking, right beside me." and far asks "A predator is approaching, still
some distance away." Both go on with "Do I flee, hide, freeze, or rally others
to defend?" and the epoch and weather. The context carries `predator_near` or
`predator_far`. Those are the gates of the first two `predator_defense` copies
(far, then near), so each situation reaches one of them. The third copy has no
gate. This is so since 0.6.2. Up to 0.6.1 the far text said the predator was
"attacking near" and the near text "attacking at close range", and the gate
tags were `flee` (far) and `rally` (near), which name actions, not situations.
The founder sentence of predator defense and stealth also said "near" (see
"Condition markers"). `--predator-situation 0.6.1` restores all three (below).

**Shelter from weather.** When the weather is not mild, the context carries
`weather`, `harsh` and the weather's name, and a `weather` trigger fires (below
`predator`, above `breed`) until the creature is sheltered. Weather damage is
multiplied by `shelter_factor` (0.3) within `SHELTER_RADIUS` of a tree, and by
`huddle_factor` (0.6) in the cold within `HUDDLE_RADIUS` of another creature.
The climate templates carry no behavioral markers, so a marker-free climate gene
endures on its climate-resistance stat.

**Hiding.** Rocks are boulders, big enough to hide behind. `[!hide]` sends a
creature to the far side of the nearest boulder from the predator, and the tick
loop keeps it there while the predator moves. A hidden creature (see
`sim.is_hidden`) cannot be targeted. With no prey in sight the predator walks to
where it last saw its target, and leaves after `predator_give_up` seconds.

**Sneak and sprint.** A sneaking creature counts as `sneak_detection` (2.0) times
farther away when the predator picks a target. Sprinting multiplies energy drain
by `sprint_cost` (2.0).

**Regular checks.** A creature runs
four checks: danger (the predator within 8), weather (harsh and unsheltered),
hunger (energy below 50) and breeding (ready, with a ready partner close). Each
that fires has an urgency, and the most urgent decides, ties going in that
order. With none firing, the general check decides. The checks run on the core
module `bear.checks` (`brain.CREATURE_CHECKS`, `design/checks.md`). A decision
retrieves only among the templates that answer its check, and resolves them down
the ranking (`brain.resolve`). A check whose answers cannot be carried out, such
as an approach to food with none in the world or a hide with no boulder, gives
way to the next check, and finally to the general one.

**Condition markers.** A gene says
which checks it answers with `[!on(danger)]`, `[!on(weather)]`, `[!on(hunger)]`
or `[!on(breeding)]`, and a gene with none answers the general check. A
condition is part of the allele's text, so it is inherited, conserved,
reinterpreted or lost as the marker mode allows. It is not an action. Founders
get their locus's condition as a sentence (`gene_engine.FOUNDER_CONDITIONS`):
danger for predator defense and stealth, weather for climate survival, hunger for
foraging and breeding for mating. For predator defense and stealth the sentence
is "It acts on this when a predator appears" since 0.6.2. Before, it was "when a
predator is near", which `--predator-situation 0.6.1` keeps. A founder file's
allele that already carries a condition gets no sentence. The other loci start unregulated. The thresholds and urgencies are
`sim_params` entries. Rabies stays outside the checks. Trait strengths
(`bear_strength`) and behavior profiles still see the whole genome. A bred
child's persona answers no check.

**Tuning.** `weather_damage`, `shelter_factor`, `huddle_factor`,
`predator_give_up`, `sneak_detection` and `sprint_cost` are `World.sim_params`
entries, and a run's metadata records every sim param.

## Founder alleles

`BEAR_FOUNDER_ALLELES` names a reviewed file, written by
`analysis/interpret_founders.py`, that maps each founder allele to the text
founders use. It makes founders consistent with the marker table. Every marker
mode builds founders from it, so all arms start from the same alleles. A
replacement carrying a marker outside the table is refused at load.

## Run log

The metadata records the ploidy, the mutation rate, the marker mode, the founder
file (path and SHA-256), the marker table (signatures and SHA-256) and the sim
params. Death records and the `final.survivors` list share one format:

- `offspring`, the births the creature actually parented, and `children`, its
  matings. Once the population is at its cap most matings produce no child, so
  `children` runs about 4.5 times `offspring` and is a poor fitness measure.
- time hidden, time sheltered, weather damage taken and predator attacks
  received
- `genotype`: every allele at every locus, with its label (`a`, `b`, or none for
  a haploid gene), id, text, conditions, dominance score and origin. The logged `genes` show
  only the expressed allele.
- `assay`: the common-garden assay (below)

Each birth record also carries `child_genotype`. An allele's origin is
`{"op", "parent", "from"}`, with `op` one of `inherited`, `mutated`,
`spontaneous` or `blended`, and `from` the id of the allele it was rewritten
from. A founder allele has no origin. `mutation_log` lists every mutation with
its locus, operator, marker mode, the allele ids before and after, and the
markers before and after. That is the mutation spectrum, measured in the run.
Each action-log entry names the `locus` and `allele` (id) that decided, when a
gene's markers did, and `decided_by`, the check whose gene decided. That differs
from `trigger` when the most urgent check could not act. Under `checks` it lists
every check asked, with its urgency, whether it decided, the locus, allele and
markers of its answer, and how many answers it refused, including checks that
lost or gave way.

With `--shadow on`, death and survivor records also carry `shadow_genotype`,
birth records `child_shadow_genotype`, and each `mutation_log` entry says which
`genome` it hit (`real` or `shadow`).

In conserve mode each mutation's entry also carries `placements`: for every
marker, its `fit` to the clause it was placed in, and that fit's `meaning` and
`source` parts. A meaning score below the embedding interpreter's calibrated
radius (0.60 for bge-base) marks an allele whose words no longer mean its marker.

With `--chunk-size`, every chunk file carries the run's metadata and the
mutations made during that chunk.

`--mutation-rate` sets the per-locus probability of mutation at each birth
(default 0.15, and 0 turns mutation off).

## Population ceiling, speech and the language model

- **`--max-population`** (default 50) is a ceiling, not a cap that throws births
  away. `sim.density_factor` makes a ready pair mate with probability 1.0 up to
  60% of the ceiling, falling to 0.15 just below it and 0 at it, on every path
  to mating. Births already queued when the world fills are counted in
  `final.discarded_births`. Food and weather are meant to hold the population
  below the ceiling.
- **`--speech off`** stops the language model writing social replies. Greetings
  and chats then take the same gene-marker path as every other decision. Speech
  carries nothing that affects fitness, so experiment runs can leave it off.
- **`--no-llm`** creates no language model at all: speech off and curated
  founder names. It is refused when mutation, blending or the LLM interpreter
  would need a model. With mutation off, a run then needs only the embedding
  model.

- **`--api-key-env NAME`** sends the key held in the variable `NAME` to the
  `--base-url` server.
  Without it the OpenAI backend sends `OPENAI_API_KEY`, which is OpenAI's own
  key. A named variable that is unset, or one given without `--base-url`, is
  refused. The metadata records the variable's name and the server's URL, never
  the key. `run.py` reads the repository root's `.env`.
- **`--model` needs `--base-url`**, except for Claude and Ollama Cloud (`-cloud`)
  models. Without a server, a named model would go to LM Studio if running, or
  else to OpenAI's API, so the run is refused. For Ollama, pass
  `--base-url http://localhost:11434/v1`.

**Experiment runs use `run.py --ticks N`, not `--headless`.** `--ticks` runs the
full live simulation (BEAR brain, every logged field) and saves and exits at the
tick limit. That is how the published selection runs were made. `--headless`
is an older fast path that writes a reduced log (no death or action log) and
runs the BEAR brain only for blend recombination, so in a locus run nothing
makes decisions.

## Controls and assays

- **`BEAR_EXPRESSION`**: `situational` (the default) or `fixed`. Under `fixed`,
  every decision retrieves with one neutral query and no situational tags, among
  all the templates of its check, so a creature gives the same answer to each
  check everywhere. The language model's social replies still see the
  situation.
- **Common-garden assay**: `brain.common_garden_assay` tests a creature in seven
  fixed situations (predator near, predator far, cold, storm, hungry, ready to
  breed, idle) and records the behavioral markers of the decision the simulator
  would make in each, without the language model. A genome does not change after
  birth here, so it is computed once, when the creature's record is written.
  `brain.assay_decisions` returns the deciding instruction itself. The assay
  decides as the simulation does, through the checks, in a garden holding a
  tree, a boulder and food out of sight, so that every action can be carried
  out. It resets the creature's state, health included, so a creature hurt when
  its record was written is assayed as a healthy one (since 26 Nov 2026. Before,
  health was kept, and below half health adds two tags to the situation).
  `--assay-health keep` restores the old assay, as the ALife runs made it
  (default `reset`).
- **`--names-in-match off|on`**: off (the default since 26 Nov 2026) keeps every
  creature's name out of the text its genes are
  retrieved by. No gene is tagged with a name and a bred creature has no
  persona entry. On restores the behavior up to bear 0.5.0 and in the ALife
  runs, where a gene copy carried the name of every creature it passed through
  and the names changed 1.4% of predator decisions. Live runner
  only.
- **`--retrieval current|0.3`**: current (the default) is the library's own
  retrieval. 0.3 turns on every `Config.restore_*` switch that bear 0.4.0 to
  0.4.2 added, which brings back bear 0.3's retrieval, the one the ALife runs used.
  Those releases fixed how a search pools, orders and
  resolves its candidates. In this simulation the two differ only where a search
  has no gate, as the breed probe of physiology has. With the ALife founder file,
  fixed physiology's breed strength is 0.556 with 0.3 and 0.497 with current.
  The chance to breed on meeting scales with it only when breeding is autonomous
  (`--bear-disabled`, or `--headless` without blend recombination). With the
  BEAR brain on, a gene's breed marker starts each mating, so only the logged
  `physiology_values` differ. Live and headless runners, and
  `analysis/crosses.py`, which also takes `--template-defaults` and
  `--names-in-match`.
- **`--predator-situation current|0.6.1`**: current (the default since 0.6.2)
  describes the predator's two situations by how far away it is and gates them
  with `predator_near` and `predator_far` (see "The predator's two situations").
  0.6.1 restores the texts, the `flee` and `rally` gate tags and the founder
  sentence "when a predator is near" of 0.6.1 and earlier, which the ALife runs
  used. The situations and gates change only predator decisions, since the two
  gated copies are out of every other search. The founder sentence is part of
  the predator-defense and stealth alleles' text, so it also reaches whatever
  reads that text, such as physiology from gene wording, fixed physiology (the
  founders' mean) and allele ids. Live and headless runners, and
  `analysis/crosses.py`.
- **`--shadow on`**: every creature carries a neutral shadow genome, inherited
  by the same rules as its real genome (`gene_engine.inherit_genome`) from its
  own random stream, and never expressed. Its allele frequencies move by drift
  and mutation alone, which makes it the control for selection (H3). Live runner
  only.
- **Controlled crosses**: `analysis/crosses.py` crosses a flee allele with a
  rally allele, Mendel-style, with distinct and with tied dominance scores, and
  scores parents, F1 and F2 with the assay. It also crosses every flee-only
  allele with every rally-only allele as tied heterozygotes (H4b). CPU only, no
  language model. `--physiology genetic|fixed` should match the runs compared
  with. The harness applies it as the simulator does, so under `fixed` no skill
  comes from the gait gene (before 26 Nov 2026 it always read skills from the
  gait gene).
- **Isolating the markers.**
  `--physiology fixed` gives every creature the founder mean physiology.
  `--spontaneous-fraction` sets the share of mutations that write a new allele
  from nothing. `--template-defaults off` lets only a gene's own markers act.
  `--founder-draw locus|archetype` says whether founders draw each locus
  separately (the default) or copy one archetype. Live runner only.
- **The rewrites' sampling.**
  `--top-p` and `--top-k` set the sampling of every model call in the gene
  engine. Unset, the server's defaults apply. The metadata records what was
  sent as `rewrite_sampling`.

## Testing Checklist

- [ ] Creatures with different gene profiles move differently when idle (visible behavioral differentiation from fast path alone)
- [ ] Food seeking works: hungry creatures pursue food, well-fed ones don't
- [ ] Epochs cycle and visibly change behavior (famine = desperate food seeking, predator_bloom = more fights)
- [ ] Weather changes and applies HP damage proportional to climate_survival stat
- [ ] LLM dialogue still works (slow path triggers, speech bubbles, action markers)
- [ ] LLM movement targets override fast-path movement
- [ ] Breeding produces offspring with blended stats and behavior profiles
- [ ] BEAR-off toggle disables both paths (creatures all behave identically)
- [ ] Population statistics update and display correctly
- [ ] No performance issues at 12 creatures + 20 Hz tick rate
