"""config/curiosity.toml is validated on load; a typo must fail loudly (docs/curiosity/PLAN.md, 14.1)."""

import copy
import tomllib

import pytest

from pia.curiosity import fields
from pia.curiosity.fields import CuriosityConfigError


def raw() -> dict:
    with open(fields.CONFIG_FILE, "rb") as handle:
        return tomllib.load(handle)


def test_the_committed_config_loads_and_is_consistent_with_the_taxonomy():
    config = fields.load(check_taxonomy=True)
    assert len(config.fields) >= 20
    assert {"familiar", "adjacent", "unexpected"} == set(config.presets["balanced"].mix())
    assert config.presets["balanced"].mix() == {"familiar": 3, "adjacent": 3, "unexpected": 2}
    for item in config.fields.values():
        assert 3 <= len(item.neighbours) <= 5
        for neighbour in item.neighbours:
            assert neighbour in config.fields and neighbour != item.slug
        assert set(item.domains) <= fields.taxonomy_slugs()
        assert set(item.topics) <= fields.KNOWN_TOPICS


def test_every_preset_fills_exactly_one_set_and_respects_its_far_afield_floor():
    for name, preset in fields.load().presets.items():
        assert sum(preset.mix().values()) == 8, name
        assert preset.unexpected >= preset.min_unexpected >= 1


def test_an_unknown_neighbour_is_refused():
    data = copy.deepcopy(raw())
    data["field"][0]["neighbours"] = ["mathematics", "physics", "no-such-field"]
    with pytest.raises(CuriosityConfigError, match="no-such-field"):
        fields.parse(data)


def test_an_unknown_linked_space_is_refused():
    data = copy.deepcopy(raw())
    data["field"][3]["domains"] = ["not-a-space"]
    with pytest.raises(CuriosityConfigError, match="not-a-space"):
        fields.parse(data, fields.taxonomy_slugs())


def test_an_unknown_wikipedia_label_is_refused():
    data = copy.deepcopy(raw())
    data["field"][0]["topics"] = ["made-up-label"]
    with pytest.raises(CuriosityConfigError, match="made-up-label"):
        fields.parse(data)


def test_a_preset_that_does_not_fill_a_set_is_refused():
    data = copy.deepcopy(raw())
    data["exploration"]["balanced"]["familiar"] = 4
    with pytest.raises(CuriosityConfigError, match="8 slots"):
        fields.parse(data)


def test_a_duplicate_field_is_refused():
    data = copy.deepcopy(raw())
    data["field"].append(copy.deepcopy(data["field"][0]))
    with pytest.raises(CuriosityConfigError, match="twice"):
        fields.parse(data)


def test_title_filters_reject_lists_timelines_years_and_disambiguations():
    config = fields.load()
    for bad in ("List of unsolved problems in physics", "Timeline of the history of mathematics", "Outline of physics", "1969", "Mercury (disambiguation)",
                "2024 United States presidential election", "Deaths in 2025", "Glossary of calculus", "Wikipedia:About", "Fashion in 2019"):
        assert config.excluded_title(bad), bad
    for good in ("Antikythera mechanism", "Braess's paradox", "Gödel's incompleteness theorems", "Great Oxidation Event", "Listeria"):
        assert not config.excluded_title(good), good
