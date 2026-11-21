"""Composing a set of eight discoveries from the pool (docs/curiosity/PLAN.md, 8.3, 8.5, 8.6).

Pure: the profile, the pool, the history and the random generator are all passed in, so the same inputs and seed give the
same set and every property can be tested by simulation. The dimension of a discovery (Familiar ground, Next door, Far
afield) is computed here from the current interest model; nothing stores it on the discovery.
"""

import random
import re
from dataclasses import dataclass, field

from pia.curiosity.fields import DIMENSION_NAMES, DIMENSIONS, CuriosityConfig
from pia.curiosity.model import Profile, dimension_satisfaction

SET_SIZE = 8
MAX_PER_FIELD = 2
MAX_PER_ANGLE = 3
SLOT_ORDER = ("unexpected", "adjacent", "familiar")  # scarcest first
OVERFLOW_ORDER = ("adjacent", "familiar", "unexpected")  # where a slot goes when its own dimension runs dry
RATED_WINDOW = 40
MIN_RATINGS = 6
SHIFT_GAP = 0.15
NEAR_DUPLICATE = 0.6  # share of the shorter text's content words (and at least three) beyond which two ideas are one idea in two framings
NEAR_DUPLICATE_WORDS = 3
FAR_FLOOR_SCORE = 0.35  # Far afield never fully forgets a field the owner dislikes; only muting removes one

_STOP = frozenset("""that this with from have been were will would could their there these those which when where what while about into over under than then
them they your more most some such only also both each other same very much many make made like just even still ever being does done every between""".split())


@dataclass
class History:
    """What the composer needs to know about the past, gathered from the database by `sets.gather_history`."""

    last_set_fields: set[str] = field(default_factory=set)
    shown_30d: dict[str, int] = field(default_factory=dict)  # field -> times shown in the last 30 days
    recent_ideas: list[str] = field(default_factory=list)  # title + central idea of discoveries in the last three sets
    rated: list[tuple[str, str]] = field(default_factory=list)  # (dimension, interest) of the last rated discoveries, newest first
    liked_titles: dict[str, str] = field(default_factory=dict)  # theme -> title of a discovery the owner enjoyed
    titles: dict[int, str] = field(default_factory=dict)  # discovery id -> title, for "Connects to ..." notes
    shown_keys: set[str] = field(default_factory=set)


@dataclass
class Composed:
    items: list[dict]  # {discovery_id, dimension, why, score}, in page order
    plan: dict
    partial: bool = False

    @property
    def mix(self) -> dict[str, int]:
        mix = {dimension: 0 for dimension in DIMENSIONS}
        for item in self.items:
            mix[item["dimension"]] += 1
        return mix


def content_words(text: str) -> set[str]:
    words = set()
    for word in re.findall(r"[a-z]{4,}", text.lower()):
        if word in _STOP:
            continue
        for suffix in ("ing", "ed", "es", "s"):
            if word.endswith(suffix) and len(word) - len(suffix) >= 4:
                word = word[: -len(suffix)]
                break
        words.add(word)
    return words


def near_duplicate(a: str, b: str) -> bool:
    """Two framings of one idea share most of the shorter text's content words. At least three must be shared, so two ideas that merely
    use one common term are not confused."""
    wa, wb = content_words(a), content_words(b)
    shared = wa & wb
    if len(shared) < NEAR_DUPLICATE_WORDS:
        return False
    return len(shared) / min(len(wa), len(wb)) >= NEAR_DUPLICATE


def adaptive_mix(config: CuriosityConfig, exploration: str, rated: list[tuple[str, str]]) -> tuple[dict[str, int], str]:
    """The target mix for the exploration setting, shifted by at most one slot toward the dimension the owner rates best (3.2, 8.3)."""
    preset = config.presets[exploration]
    mix = preset.mix()
    stats = dimension_satisfaction(rated[:RATED_WINDOW])
    eligible = {dimension: mean for dimension, (mean, count) in stats.items() if count >= MIN_RATINGS}
    if len(eligible) < 2:
        return mix, ""
    best = max(eligible, key=eligible.get)
    worst = min(eligible, key=eligible.get)
    if best == worst or eligible[best] - eligible[worst] < SHIFT_GAP:
        return mix, ""
    floor = preset.min_unexpected
    base = preset.mix()
    if mix[worst] - 1 < max(base[worst] - 1, floor if worst == "unexpected" else 0) or mix[best] + 1 > base[best] + 1:
        return mix, ""
    mix[worst] -= 1
    mix[best] += 1
    return mix, f"{DIMENSION_NAMES[worst]} to {DIMENSION_NAMES[best]}"


def _percentile_views(pool: list[dict], field_slug: str, fraction: float) -> float:
    views = sorted(d["concept_quality"].get("views30", 0) for d in pool if d["field"] == field_slug)
    if not views:
        return float("inf")
    return views[min(len(views) - 1, int(fraction * (len(views) - 1)))]


def why(profile: Profile, config: CuriosityConfig, discovery: dict, dimension: str, history: History) -> str:
    name = config.fields[discovery["field"]].name if discovery["field"] in config.fields else discovery["field"]
    if dimension == "familiar":
        state = profile.fields[discovery["field"]]
        if state.emerging:
            return f"You've been enjoying {name}"
        theme = profile.related_established_theme(discovery)
        if theme and theme in history.liked_titles:
            return f"Because you enjoyed “{history.liked_titles[theme]}”"
        return f"In your field: {name}"
    if dimension == "adjacent":
        if discovery.get("concept_origin") == "bridge" and str(discovery.get("concept_origin_ref", "")).startswith("discovery:"):
            source_id = int(str(discovery["concept_origin_ref"]).split(":", 1)[1] or 0)
            if source_id in history.titles:
                return f"Connects to “{history.titles[source_id]}”"
        established = profile.established_fields()
        near = [slug for slug in discovery.get("fields", []) if slug in established]
        near += [slug for slug in config.neighbours_of(discovery["field"]) if slug in established]
        near += [slug for slug in established if discovery["field"] in config.neighbours_of(slug)]
        if near:
            return f"Next door to {config.fields[near[0]].name}"
        theme = profile.related_established_theme(discovery)
        if theme and theme in history.liked_titles:
            return f"Because you enjoyed “{history.liked_titles[theme]}”"
        return "Next door to your interests"
    return "Far afield: something new"


def compose(pool: list[dict], profile: Profile, config: CuriosityConfig, exploration: str, history: History, rng: random.Random, *,
            size: int = SET_SIZE, seed: int | None = None) -> Composed:
    """Choose up to `size` discoveries. A set short of qualifying discoveries is partial, never padded below the quality floor."""
    target, shift = adaptive_mix(config, exploration, history.rated)
    candidates = []
    for discovery in pool:
        if discovery.get("concept_key") in history.shown_keys:
            continue
        dimension = profile.dimension(discovery)
        if dimension is not None:
            candidates.append((discovery, dimension))

    theta_field = {slug: profile.sample_field(rng, slug) for slug in config.fields}
    theta_angle = {angle: profile.sample_angle(rng, angle) for angle in config.angles}
    popular_cut = {slug: _percentile_views(pool, slug, float(config.model["popular_percentile"])) for slug in {d["field"] for d, _ in candidates} if profile.penalise_popular(slug)}
    scored: dict[str, list[tuple[float, dict]]] = {dimension: [] for dimension in DIMENSIONS}
    for discovery, dimension in candidates:
        slug = discovery["field"]
        quality = float(discovery.get("score") or 0.5)
        if slug in popular_cut and discovery["concept_quality"].get("views30", 0) > popular_cut[slug]:
            quality *= float(config.model["popular_penalty"])
        angle = theta_angle.get(discovery["angle"], 0.5)
        if dimension == "unexpected":
            novelty = 1.0 / (1.0 + history.shown_30d.get(slug, 0))
            value = quality * novelty * (0.6 + 0.4 * angle) * max(FAR_FLOOR_SCORE, theta_field[slug])
        else:
            fit = 1.0 - 0.2 * abs(discovery["level"] - profile.level_for(slug))
            fresh = 0.7 if slug in history.last_set_fields else 1.0
            value = quality * theta_field[slug] * (0.7 + 0.3 * angle) * fit * fresh
        scored[dimension].append((value, discovery))
    for dimension in DIMENSIONS:
        scored[dimension].sort(key=lambda pair: (-pair[0], pair[1]["id"]))

    chosen: list[dict] = []
    per_field: dict[str, int] = {}
    per_angle: dict[str, int] = {}
    used_themes: set[str] = set()
    chosen_ideas: list[str] = []
    taken: set[int] = set()
    shortfall: dict[str, int] = {}

    def allowed(discovery: dict) -> bool:
        if discovery["id"] in taken or per_field.get(discovery["field"], 0) >= MAX_PER_FIELD or per_angle.get(discovery["angle"], 0) >= MAX_PER_ANGLE:
            return False
        if used_themes & set(discovery.get("themes", [])):
            return False
        idea = f"{discovery['title']} {discovery['central_idea']}"
        return not any(near_duplicate(idea, other) for other in chosen_ideas + history.recent_ideas)

    def place(discovery: dict, dimension: str, value: float) -> None:
        taken.add(discovery["id"])
        per_field[discovery["field"]] = per_field.get(discovery["field"], 0) + 1
        per_angle[discovery["angle"]] = per_angle.get(discovery["angle"], 0) + 1
        used_themes.update(discovery.get("themes", []))
        chosen_ideas.append(f"{discovery['title']} {discovery['central_idea']}")
        chosen.append({"discovery": discovery, "dimension": dimension, "value": value})

    def take(dimension: str) -> bool:
        for value, discovery in scored[dimension]:
            if allowed(discovery):
                place(discovery, dimension, value)
                return True
        return False

    far_fallbacks = 0

    def take_far_fallback() -> bool:
        """A broad owner can make every remaining field look familiar or next door. Far afield must still exist (8.6), so it falls
        back to the discoveries from the fields the owner has seen least: the least evidence, then the least shown lately."""
        reserve = [(profile.fields[d["field"]].evidence, history.shown_30d.get(d["field"], 0), -v, d["id"], d, v) for v, d in scored["adjacent"] + scored["familiar"] if allowed(d)]
        if not reserve:
            return False
        reserve.sort(key=lambda row: row[:4])
        _, _, _, _, discovery, value = reserve[0]
        place(discovery, "unexpected", value)
        return True

    leftover = 0
    for dimension in SLOT_ORDER:
        missed = 0
        for _ in range(target[dimension]):
            if take(dimension):
                continue
            if dimension == "unexpected" and take_far_fallback():
                far_fallbacks += 1
                continue
            missed += 1
        if missed:
            shortfall[dimension] = missed
            leftover += missed
    while leftover > 0 and len(chosen) < size:
        for dimension in OVERFLOW_ORDER:
            if leftover > 0 and take(dimension):
                leftover -= 1
                break
        else:
            break

    ordered = _interleave(chosen)
    items = [{"discovery_id": c["discovery"]["id"], "dimension": c["dimension"], "score": round(c["value"], 5),
              "why": why(profile, config, c["discovery"], c["dimension"], history)} for c in ordered]
    composed = Composed(items=items, plan={}, partial=len(items) < size)
    composed.plan = {"exploration": exploration, "target": target, "actual": composed.mix, "shortfall": shortfall, "seed": seed, "shift": shift,
                     "pool": len(pool), "eligible": len(candidates), "far_fallbacks": far_fallbacks}
    return composed


def _interleave(chosen: list[dict]) -> list[dict]:
    """Lead with the highest-scoring discovery, then alternate dimensions so the page does not read as three blocks."""
    if not chosen:
        return []
    by_dimension: dict[str, list[dict]] = {dimension: [] for dimension in DIMENSIONS}
    for entry in sorted(chosen, key=lambda e: -e["value"]):
        by_dimension[entry["dimension"]].append(entry)
    lead = max(chosen, key=lambda e: e["value"])["dimension"]
    cycle = [lead] + [d for d in DIMENSIONS if d != lead]
    out: list[dict] = []
    while any(by_dimension.values()):
        for dimension in cycle:
            if by_dimension[dimension]:
                out.append(by_dimension[dimension].pop(0))
    return out
