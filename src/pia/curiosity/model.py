"""The Curiosity interest model: pure functions from recorded behaviour to Beta posteriors (docs/curiosity/PLAN.md, 8.1, 9).

There is no stored profile. The model is recomputed from `cur_feedback`, `cur_events`, the discoveries' fields, angles and
themes, `cur_field_prefs` and a read-only look at the main profile. That makes undo exact (clearing a rating removes its
evidence completely), keeps every number explainable, and lets the weights change without a migration.

Arms are Beta(alpha, beta): one per field, per angle and per theme. Evidence is multiplied by 0.5 ** (age / half-life),
so an old phase of enthusiasm fades. Priors from the main profile are never decayed. Nothing here writes to the database.
"""

import math
import random
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from pia.curiosity.fields import DIMENSIONS, CuriosityConfig
from pia.store.db import parse_ts

POSITIVE = ("very", "interesting")


@dataclass
class Arm:
    alpha: float
    beta: float
    prior_alpha: float
    prior_beta: float

    @property
    def mean(self) -> float:
        return self.alpha / (self.alpha + self.beta)

    @property
    def evidence(self) -> float:
        """How much has actually been observed, apart from the prior."""
        return max(0.0, self.alpha + self.beta - self.prior_alpha - self.prior_beta)

    @property
    def uncertainty(self) -> float:
        """Standard deviation of the Beta: the 'quiet uncertainty band' the Interests page draws."""
        total = self.alpha + self.beta
        return math.sqrt(self.alpha * self.beta / (total * total * (total + 1)))

    def sample(self, rng: random.Random) -> float:
        return rng.betavariate(max(self.alpha, 1e-3), max(self.beta, 1e-3))


@dataclass
class FieldState(Arm):
    slug: str = ""
    prior_established: bool = False
    established: bool = False
    emerging: bool = False
    muted: bool = False
    preference: str | None = None
    level_offset: float = 0.0
    knew: int = 0

    @property
    def state(self) -> str:
        if self.muted:
            return "muted"
        if self.emerging:
            return "emerging"
        return "established" if self.established else "exploring"


@dataclass
class ProfileInputs:
    """Everything the model reads, as plain data, so tests can build it without a database."""

    discoveries: dict[int, dict]  # id -> {field, fields, angle, themes, minutes, created_at, concept_key}
    feedback: dict[int, dict]  # discovery id -> {interest, difficulty, updated_at}
    events: list[dict]  # {discovery_id, kind, value, ref, created_at}
    prefs: dict[str, str] = field(default_factory=dict)
    domain_weights: dict[str, float] = field(default_factory=dict)  # PIA space slug -> weight
    rated_domains: set[str] = field(default_factory=set)  # PIA spaces that hold a topic rated level >= 2
    start_level: int = 3


@dataclass
class Evidence:
    kind: str  # 'field' | 'angle' | 'theme'
    key: str
    alpha: float
    beta: float
    at: datetime
    signal: str = ""


class Profile:
    def __init__(self, config: CuriosityConfig, fields: dict[str, FieldState], angles: dict[str, Arm], themes: dict[str, Arm],
                 difficulty: dict[str, float], positives: dict[str, int], start_level: int):
        self.config = config
        self.fields = fields
        self.angles = angles
        self.themes = themes
        self._difficulty = difficulty
        self.positives = positives
        self.start_level = start_level

    # ----- difficulty -----

    def level_for(self, field_slug: str) -> int:
        """The target reading level for a field: the starting level moved by its Too easy, Too advanced and Knew this feedback."""
        value = self.start_level + self._difficulty.get(field_slug, 0.0)
        return max(1, min(5, int(round(value))))  # round half to even: 3.5 -> 4 and 2.5 -> 2, symmetric around the middle

    # ----- dimensions -----

    def established_fields(self) -> set[str]:
        return {slug for slug, state in self.fields.items() if state.established and not state.muted}

    def dimension(self, discovery: dict) -> str | None:
        """Familiar ground, Next door or Far afield for this discovery, right now. None when its field is muted."""
        primary = self.fields.get(discovery["field"])
        if primary is None or primary.muted:
            return None
        if primary.established:
            return "familiar"
        established = self.established_fields()
        if any(slug in established for slug in discovery.get("fields", [])):
            return "adjacent"
        model = self.config.model
        for theme in discovery.get("themes", []):
            arm = self.themes.get(theme)
            if arm and arm.mean >= model["theme_adjacent_mean"] and arm.evidence >= model["theme_adjacent_min_evidence"]:
                return "adjacent"
        for slug in established:
            if discovery["field"] in self.config.neighbours_of(slug) or slug in self.config.neighbours_of(discovery["field"]):
                return "adjacent"
        return "unexpected"

    def related_established_theme(self, discovery: dict) -> str | None:
        """A strongly liked theme the discovery shares, for the 'Because you enjoyed ...' reasoning."""
        model = self.config.model
        best = None
        for theme in discovery.get("themes", []):
            arm = self.themes.get(theme)
            if arm and arm.mean >= model["theme_adjacent_mean"] and arm.evidence >= model["theme_adjacent_min_evidence"]:
                if best is None or arm.mean > self.themes[best].mean:
                    best = theme
        return best

    def penalise_popular(self, field_slug: str) -> bool:
        """Knew this at least twice in a field: steer away from the most-viewed concepts there (9.3)."""
        state = self.fields.get(field_slug)
        return bool(state and state.knew >= int(self.config.model["popular_knew_count"]))

    # ----- sampling -----

    def sample_field(self, rng: random.Random, slug: str) -> float:
        return self.fields[slug].sample(rng)

    def sample_angle(self, rng: random.Random, angle: str) -> float:
        arm = self.angles.get(angle)
        return arm.sample(rng) if arm else 0.5

    def top_angles(self, count: int = 3) -> list[tuple[str, Arm]]:
        ranked = [(slug, arm) for slug, arm in self.angles.items() if arm.evidence > 0]
        return sorted(ranked, key=lambda pair: pair[1].mean, reverse=True)[:count]

    def top_themes(self, count: int = 8) -> list[tuple[str, Arm]]:
        ranked = [(slug, arm) for slug, arm in self.themes.items() if arm.evidence > 0]
        return sorted(ranked, key=lambda pair: (pair[1].mean, pair[1].evidence), reverse=True)[:count]


# ---------------------------------------------------------------------------------------------------------
# Priors from the main profile (read-only)
# ---------------------------------------------------------------------------------------------------------


def field_prior(config: CuriosityConfig, slug: str, domain_weights: dict[str, float], rated_domains: set[str], preference: str | None) -> tuple[float, float, bool]:
    """(alpha, beta, established_on_day_one) for a field, from the main profile's spaces and rated topics."""
    priors = config.priors
    linked = [domain for domain in config.fields[slug].domains if domain in domain_weights]
    established = any(domain_weights[d] >= priors["priority_weight"] or d in rated_domains for d in linked)
    if established:
        alpha, beta = priors["established"]
    elif any(domain_weights[d] > 0 for d in linked):
        alpha, beta = priors["linked"]
    elif linked:  # every linked space is hidden: still eligible for Far afield, but not assumed to be liked
        alpha, beta = priors["hidden"]
    else:
        alpha, beta = priors["unlinked"]
    if preference == "more":
        alpha += priors["more_alpha"]
    elif preference == "less":
        beta += priors["less_beta"]
    return float(alpha), float(beta), established


# ---------------------------------------------------------------------------------------------------------
# Evidence from behaviour
# ---------------------------------------------------------------------------------------------------------


def _w(config: CuriosityConfig, group: str, name: str) -> tuple[float, float]:
    entry = config.weights[group][name]
    return float(entry["a"]), float(entry["b"])


def _sections_fraction(ref: str) -> float:
    """'sections=4/5' -> 0.8"""
    try:
        reached, total = ref.split("=", 1)[1].split("/")
        return min(1.0, float(reached) / max(1.0, float(total)))
    except (IndexError, ValueError):
        return 0.0


def derive_signals(config: CuriosityConfig, discovery: dict, feedback: dict | None, events: list[dict]) -> list[tuple[str, datetime, float, float, str]]:
    """Turn what happened to one discovery into signals: (name, when, delta_alpha, delta_beta, ref).

    The rules for reading, bouncing and revisiting live here (and only here), derived from the raw events, so they can
    change without touching the data (9.2). Rated discoveries have their implicit evidence halved (9.1).
    """
    out: list[tuple[str, datetime, float, float, str]] = []
    engagement = config.engagement
    rated = bool(feedback and feedback.get("interest"))
    half = float(config.weights["spread"]["implicit_when_rated"]) if rated else 1.0

    def add(name, at, weight, scale=1.0, ref=""):
        a, b = weight
        out.append((name, at, a * scale, b * scale, ref))

    if feedback and feedback.get("interest"):
        stamp = parse_ts(feedback["updated_at"])
        add(f"rating:{feedback['interest']}", stamp, _w(config, "interest", feedback["interest"]))

    opens = sorted((parse_ts(e["created_at"]) for e in events if e["kind"] == "open"))
    dwell = [e for e in events if e["kind"] == "dwell"]
    active = sum(float(e["value"]) for e in dwell)
    reached = max((_sections_fraction(e["ref"]) for e in dwell), default=0.0)
    last_dwell = max((parse_ts(e["created_at"]) for e in dwell), default=None)
    expected = max(60.0, float(discovery.get("minutes", 5)) * 60.0)
    if opens:
        add("open", opens[0], _w(config, "implicit", "open"), half)
        # a revisit: opened again at least six hours after the first open, counted once per day
        days_seen = set()
        for later in opens[1:]:
            if later - opens[0] >= timedelta(hours=float(engagement["revisit_hours"])) and later.date() not in days_seen:
                days_seen.add(later.date())
                add("revisit", later, _w(config, "implicit", "revisit"), half)
        engaged = active >= max(float(engagement["min_active_seconds"]), float(engagement["min_read_fraction"]) * expected) and reached >= float(engagement["min_sections_fraction"])
        if engaged:
            when = last_dwell or opens[0]
            add("read", when, _w(config, "implicit", "read"), half)
            if active >= float(engagement["deep_read_fraction"]) * expected:
                add("deep_read", when, _w(config, "implicit", "deep_read"), half)
        elif dwell and active < float(engagement["bounce_seconds"]) and not rated:
            add("bounce", last_dwell, _w(config, "implicit", "bounce"))
    saves = [e for e in events if e["kind"] in ("save", "unsave")]
    if saves and saves[-1]["kind"] == "save":
        add("save", parse_ts(saves[-1]["created_at"]), _w(config, "implicit", "save"), half)
    clicks = [e for e in events if e["kind"] == "source_click"]
    if clicks:
        add("source_click", parse_ts(clicks[0]["created_at"]), _w(config, "implicit", "source_click"), half)
    seen_targets = set()
    for e in events:
        if e["kind"] in ("related_click", "explore_next") and e["ref"] not in seen_targets:
            seen_targets.add(e["ref"])
            add("related_click", parse_ts(e["created_at"]), _w(config, "implicit", "related_click"), half, e["ref"])
    return out


def _decay(config: CuriosityConfig, at: datetime, now: datetime) -> float:
    age_days = max(0.0, (now - at).total_seconds() / 86400.0)
    return 0.5 ** (age_days / float(config.model["half_life_days"]))


def build_profile(config: CuriosityConfig, inputs: ProfileInputs, now: datetime) -> Profile:
    weights = config.weights["spread"]
    evidence: list[Evidence] = []
    difficulty: dict[str, float] = {}
    knew: dict[str, int] = {}
    positive_at: dict[str, list[tuple[int, datetime]]] = {}
    impressions: dict[str, list[tuple[datetime, float]]] = {}

    by_discovery: dict[int, list[dict]] = {}
    for event in inputs.events:
        if event.get("discovery_id") is not None:
            by_discovery.setdefault(event["discovery_id"], []).append(event)

    for discovery_id, discovery in inputs.discoveries.items():
        feedback = inputs.feedback.get(discovery_id)
        events = by_discovery.get(discovery_id, [])
        signals = derive_signals(config, discovery, feedback, events)
        opened = any(e["kind"] == "open" for e in events)
        # An impression without an open, and no rating, is a very small step away from the field; not engaging is not disliking.
        if not opened and not (feedback and feedback.get("interest")):
            for e in events:
                if e["kind"] == "impression":
                    a, b = _w(config, "implicit", "impression")
                    impressions.setdefault(discovery["field"], []).append((parse_ts(e["created_at"]), b))
        for name, at, da, db, ref in signals:
            field_slug = discovery["field"]
            if name == "related_click" and ref.startswith("field:"):
                target = ref.split(":", 1)[1]
                if target in config.fields:
                    evidence.append(Evidence("field", target, float(weights["related_target_field"]), 0.0, at, name))
            evidence.append(Evidence("field", field_slug, da * float(weights["primary_field"]), db * float(weights["primary_field"]), at, name))
            for secondary in discovery.get("fields", [])[:2]:
                if secondary in config.fields and secondary != field_slug:
                    evidence.append(Evidence("field", secondary, da * float(weights["secondary_field"]), db * float(weights["secondary_field"]), at, name))
            angle = discovery.get("angle")
            if angle:
                evidence.append(Evidence("angle", angle, da * float(weights["angle"]), db * float(weights["angle"]), at, name))
            for theme in discovery.get("themes", []):
                evidence.append(Evidence("theme", theme, da * float(weights["theme"]), db * float(weights["theme"]), at, name))
            if name in ("rating:very", "rating:interesting", "read", "save"):
                positive_at.setdefault(field_slug, []).append((discovery_id, at))
        if feedback and feedback.get("difficulty"):
            stamp = parse_ts(feedback.get("difficulty_at") or feedback["updated_at"])
            step = float(config.model["difficulty_easy"]) if feedback["difficulty"] == "easy" else float(config.model["difficulty_hard"]) if feedback["difficulty"] == "hard" else 0.0
            difficulty[discovery["field"]] = difficulty.get(discovery["field"], 0.0) + step * _decay(config, stamp, now)
        if feedback and feedback.get("interest") == "knew":
            stamp = parse_ts(feedback["updated_at"])
            difficulty[discovery["field"]] = difficulty.get(discovery["field"], 0.0) + float(config.model["difficulty_knew"]) * _decay(config, stamp, now)
            knew[discovery["field"]] = knew.get(discovery["field"], 0) + 1

    # Impression evidence is capped per field over a rolling window.
    cap = float(config.model["impression_cap_per_field"])
    window = timedelta(days=float(config.model["impression_window_days"]))
    for field_slug, rows in impressions.items():
        accepted: list[tuple[datetime, float]] = []
        for at, weight in sorted(rows):
            used = sum(w for t, w in accepted if at - t < window)
            allowed = max(0.0, min(weight, cap - used))
            if allowed > 0:
                accepted.append((at, allowed))
                evidence.append(Evidence("field", field_slug, 0.0, allowed, at, "impression"))

    # Priors, then decayed evidence on top.
    states: dict[str, FieldState] = {}
    for slug in config.fields:
        preference = inputs.prefs.get(slug)
        alpha, beta, prior_established = field_prior(config, slug, inputs.domain_weights, inputs.rated_domains, preference)
        states[slug] = FieldState(alpha=alpha, beta=beta, prior_alpha=alpha, prior_beta=beta, slug=slug, prior_established=prior_established,
                                  preference=preference, muted=preference == "muted", knew=knew.get(slug, 0))
    angle_arms = {slug: Arm(1.0, 1.0, 1.0, 1.0) for slug in config.angles}
    theme_arms: dict[str, Arm] = {}
    for item in evidence:
        factor = _decay(config, item.at, now)
        if item.kind == "field" and item.key in states:
            states[item.key].alpha += item.alpha * factor
            states[item.key].beta += item.beta * factor
        elif item.kind == "angle" and item.key in angle_arms:
            angle_arms[item.key].alpha += item.alpha * factor
            angle_arms[item.key].beta += item.beta * factor
        elif item.kind == "theme":
            arm = theme_arms.setdefault(item.key, Arm(1.0, 1.0, 1.0, 1.0))
            arm.alpha += item.alpha * factor
            arm.beta += item.beta * factor

    model = config.model
    horizon = now - timedelta(days=float(model["emerging_window_days"]))
    positives: dict[str, int] = {}
    for slug, state in states.items():
        recent = {discovery_id for discovery_id, at in positive_at.get(slug, []) if at >= horizon}
        positives[slug] = len(recent)
        state.established = (not state.muted) and state.mean >= float(model["established_mean"]) and (state.evidence >= float(model["established_min_evidence"]) or state.prior_established)
        state.emerging = state.established and not state.prior_established and len(recent) >= int(model["emerging_positive"])
    return Profile(config, states, angle_arms, theme_arms, difficulty, positives, inputs.start_level)


# ---------------------------------------------------------------------------------------------------------
# Loading inputs from the database (read-only)
# ---------------------------------------------------------------------------------------------------------


def load_inputs(conn: sqlite3.Connection, config: CuriosityConfig, *, start_level: int | None = None) -> ProfileInputs:
    import json

    from pia.curiosity import store

    discoveries = {}
    for row in conn.execute("SELECT id, field, fields, angle, themes, minutes, level, created_at FROM cur_discoveries"):
        discoveries[row["id"]] = {"field": row["field"], "fields": json.loads(row["fields"]), "angle": row["angle"], "themes": json.loads(row["themes"]),
                                  "minutes": row["minutes"], "level": row["level"], "created_at": row["created_at"]}
    feedback = {row["discovery_id"]: dict(row) for row in conn.execute("SELECT * FROM cur_feedback")}
    # The main profile is only READ: spaces the owner prioritises and spaces that hold a topic they rated 'highly interesting' or better.
    weights = {row["slug"]: row["weight"] for row in conn.execute("SELECT slug, weight FROM domains")}
    rated = {row["slug"] for row in conn.execute("SELECT DISTINCT d.slug FROM topics t JOIN domains d ON d.id = t.domain_id WHERE t.level >= 2")}
    if start_level is None:
        start_level = int(store.get_settings(conn)["start_level"])
    return ProfileInputs(discoveries=discoveries, feedback=feedback, events=store.events_since(conn), prefs=store.field_prefs(conn),
                         domain_weights=weights, rated_domains=rated, start_level=start_level)


def profile_for(conn: sqlite3.Connection, config: CuriosityConfig, now: datetime) -> Profile:
    return build_profile(config, load_inputs(conn, config), now)


# ---------------------------------------------------------------------------------------------------------
# Rating scores, for the adaptive mix (8.3)
# ---------------------------------------------------------------------------------------------------------

RATING_SCORE = {"very": 1.0, "interesting": 0.75, "neutral": 0.4, "not": 0.0}


def dimension_satisfaction(rated: list[tuple[str, str]], minimum: int = 6) -> dict[str, tuple[float, int]]:
    """Mean rating score per dimension over (dimension, interest) pairs; 'knew' is excluded. Returns {dimension: (mean, count)}."""
    totals: dict[str, list[float]] = {dimension: [] for dimension in DIMENSIONS}
    for dimension, interest in rated:
        if interest in RATING_SCORE and dimension in totals:
            totals[dimension].append(RATING_SCORE[interest])
    return {dimension: (sum(values) / len(values), len(values)) for dimension, values in totals.items() if len(values) >= 1}
