"""The Curiosity configuration: fields, neighbours, exploration presets, evidence weights and quality floors.

`config/curiosity.toml` is committed and non-personal. Loading it validates it, so a typo in a neighbour or a
domain link fails loudly at start-up and in the tests instead of silently weakening the recommender.
"""

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from pia.config import PROJECT_ROOT

CONFIG_FILE = PROJECT_ROOT / "config" / "curiosity.toml"
TAXONOMY_FILE = PROJECT_ROOT / "config" / "taxonomy.toml"

# Wikipedia `articletopic:` labels PIA is willing to query (measured in M0, docs/curiosity/SPIKE.md).
KNOWN_TOPICS = frozenset({
    "architecture", "biology", "business-and-economics", "chemistry", "computing", "earth-and-environment", "engineering",
    "geographical", "history", "linguistics", "literature", "mathematics", "medicine-and-health", "military-and-warfare",
    "music", "philosophy-and-religion", "physics", "politics-and-government", "society", "space", "stem", "technology",
    "transportation", "visual-arts",
})
DIMENSIONS = ("familiar", "adjacent", "unexpected")
DIMENSION_NAMES = {"familiar": "Familiar ground", "adjacent": "Next door", "unexpected": "Far afield"}
ANGLES = ("story", "idea", "puzzle", "phenomenon", "experiment", "invention", "person", "debate")
INTERESTS = ("very", "interesting", "neutral", "not", "knew")
DIFFICULTIES = ("easy", "right", "hard")
LEVEL_NAMES = {1: "Anyone", 2: "General reader", 3: "Curious undergraduate", 4: "Advanced", 5: "Specialist"}


class CuriosityConfigError(ValueError):
    """config/curiosity.toml is inconsistent."""


@dataclass(frozen=True)
class Field:
    slug: str
    name: str
    description: str
    topics: tuple[str, ...]
    terms: tuple[str, ...]
    domains: tuple[str, ...]
    neighbours: tuple[str, ...]


@dataclass(frozen=True)
class Preset:
    familiar: int
    adjacent: int
    unexpected: int
    min_unexpected: int

    def mix(self) -> dict[str, int]:
        return {"familiar": self.familiar, "adjacent": self.adjacent, "unexpected": self.unexpected}


@dataclass
class CuriosityConfig:
    fields: dict[str, Field]
    presets: dict[str, Preset]
    angles: tuple[str, ...]
    quality: dict
    weights: dict
    model: dict
    engagement: dict
    priors: dict
    set_size: int = 8
    _title_patterns: list = field(default_factory=list, repr=False)

    def field_slugs(self) -> list[str]:
        return list(self.fields)

    def neighbours_of(self, slug: str) -> tuple[str, ...]:
        return self.fields[slug].neighbours if slug in self.fields else ()

    def excluded_title(self, title: str) -> bool:
        """Deterministic title filter (section 7.2): lists, timelines, years, disambiguations, and similar."""
        if any(title.startswith(prefix) for prefix in self.quality["excluded_title_prefixes"]):
            return True
        return any(pattern.search(title) for pattern in self._title_patterns)


def _table(data: dict, key: str) -> dict:
    value = data.get(key)
    if not isinstance(value, dict):
        raise CuriosityConfigError(f"[{key}] is missing")
    return value


def taxonomy_slugs(path: Path = TAXONOMY_FILE) -> set[str]:
    with open(path, "rb") as handle:
        return {entry["slug"] for entry in tomllib.load(handle).get("domain", [])}


def parse(data: dict, domain_slugs: set[str] | None = None) -> CuriosityConfig:
    presets = {}
    for name, entry in _table(data, "exploration").items():
        preset = Preset(int(entry["familiar"]), int(entry["adjacent"]), int(entry["unexpected"]), int(entry["min_unexpected"]))
        if preset.familiar + preset.adjacent + preset.unexpected != 8:
            raise CuriosityConfigError(f"exploration preset {name} does not add up to 8 slots")
        if preset.unexpected < preset.min_unexpected:
            raise CuriosityConfigError(f"exploration preset {name} is below its own Far afield floor")
        presets[name] = preset
    for required in ("comfort", "balanced", "adventurous"):
        if required not in presets:
            raise CuriosityConfigError(f"exploration preset {required} is missing")

    angles = tuple(_table(data, "angles")["slugs"])
    if set(angles) != set(ANGLES):
        raise CuriosityConfigError("[angles] must list exactly the angles the database allows")

    raw_fields = data.get("field") or []
    fields: dict[str, Field] = {}
    for entry in raw_fields:
        slug = entry["slug"]
        if not re.fullmatch(r"[a-z][a-z0-9-]*", slug):
            raise CuriosityConfigError(f"field slug {slug!r} is not a plain lowercase slug")
        if slug in fields:
            raise CuriosityConfigError(f"field {slug} is defined twice")
        fields[slug] = Field(slug, entry["name"], entry.get("description", ""), tuple(entry["topics"]), tuple(entry.get("terms", [])),
                             tuple(entry.get("domains", [])), tuple(entry["neighbours"]))
    if len(fields) < 8:
        raise CuriosityConfigError("Curiosity needs at least 8 fields for a Far afield mix to be possible")
    for item in fields.values():
        if not item.topics:
            raise CuriosityConfigError(f"field {item.slug} has no Wikipedia topic label")
        for label in item.topics:
            if label not in KNOWN_TOPICS:
                raise CuriosityConfigError(f"field {item.slug}: unknown Wikipedia topic label {label!r}")
        if not 3 <= len(item.neighbours) <= 5:
            raise CuriosityConfigError(f"field {item.slug} needs 3 to 5 neighbours")
        for neighbour in item.neighbours:
            if neighbour not in fields:
                raise CuriosityConfigError(f"field {item.slug}: neighbour {neighbour!r} is not a field")
            if neighbour == item.slug:
                raise CuriosityConfigError(f"field {item.slug} is its own neighbour")
        if domain_slugs is not None:
            for domain in item.domains:
                if domain not in domain_slugs:
                    raise CuriosityConfigError(f"field {item.slug}: linked space {domain!r} is not in taxonomy.toml")

    quality = dict(_table(data, "quality"))
    config = CuriosityConfig(fields, presets, angles, quality, _table(data, "weights"), _table(data, "model"),
                             _table(data, "engagement"), _table(data, "priors"))
    try:
        config._title_patterns = [re.compile(pattern) for pattern in quality["excluded_title_patterns"]]
    except re.error as exc:
        raise CuriosityConfigError(f"bad excluded_title_patterns entry: {exc}") from exc
    for key in ("very", "interesting", "neutral", "not", "knew"):
        if key not in config.weights["interest"]:
            raise CuriosityConfigError(f"[weights.interest] is missing {key}")
    return config


_cached: CuriosityConfig | None = None


def load(path: Path = CONFIG_FILE, *, check_taxonomy: bool = True) -> CuriosityConfig:
    global _cached
    if path == CONFIG_FILE and _cached is not None:
        return _cached
    with open(path, "rb") as handle:
        data = tomllib.load(handle)
    config = parse(data, taxonomy_slugs() if check_taxonomy else None)
    if path == CONFIG_FILE:
        _cached = config
    return config
