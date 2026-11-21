"""Recommender simulation (docs/curiosity/PLAN.md, 14.2): a deterministic simulated owner with a hidden taste reads sets composed
from a synthetic pool of 600 discoveries over 40 sets. The properties the plan requires are asserted on the result.

The simulated owner only ever interacts through the real tables (ratings, impressions, opens, dwell), so these tests exercise
the real interest model, the real composer and the real set storage, with no model call and no network.
"""

import json
import random
from collections import Counter
from datetime import timedelta

import pytest

from pia.curiosity import fields, model, sets, store
from tests.platform_helpers import NOW, make_db

CONFIG = fields.load()
FIELD_SLUGS = list(CONFIG.fields)
ANGLES = list(CONFIG.angles)
SETS = 40
STEP = timedelta(hours=8)  # three sets a day


def word(n: int) -> str:
    """A distinct pronounceable-ish word per number, so no two synthetic ideas look alike to the near-duplicate check."""
    letters = "bcdfghjklmnpqrstvwxz"
    out = ""
    n += 1
    while n:
        n, r = divmod(n - 1, len(letters))
        out += letters[r] + "aeiou"[r % 5]
    return out + "tion"


def build_pool(conn, size=600, seed=11):
    rng = random.Random(seed)
    ids = {}
    for n in range(size):
        field = FIELD_SLUGS[n % len(FIELD_SLUGS)]
        angle = "story" if (field == "history-of-science" and n % 3 == 0) else rng.choice(ANGLES)
        themes = [f"{field}-t{rng.randrange(14)}", f"g{rng.randrange(60)}"]
        secondary = rng.sample([f for f in FIELD_SLUGS if f != field], 1)
        key = f"wd:Q{n + 1}"
        title = f"{word(n * 3)} {word(n * 3 + 1)}"
        concept_id = store.upsert_concept(conn, key=key, title=title, field=field, origin="pool", now=NOW,
                                          quality={"badge": "good", "views30": int(rng.lognormvariate(8, 1.0))})[0]
        conn.execute("UPDATE cur_concepts SET score = ?, status = 'screened' WHERE id = ?", (round(rng.uniform(0.55, 0.95), 3), concept_id))
        data = {"title": title, "hook": f"{word(n * 3 + 2)} hook", "central_idea": f"{word(n * 5)} {word(n * 5 + 1)} {word(n * 5 + 2)} {word(n * 5 + 3)} idea",
                "body": {"sections": [], "open_questions": []}, "field": field, "fields": secondary, "angle": angle, "themes": themes, "level": rng.choice([2, 3, 3, 3, 4]),
                "minutes": 6, "related": [], "model": "sim", "version": "sim"}
        ids[store.create_discovery(conn, concept_id, data, [], NOW)] = (field, angle)
    conn.commit()
    return ids


def liked_probability(field, angle, taste):
    """The hidden truth: how likely the simulated owner is to enjoy this field and angle."""
    p = taste.get("base", 0.3)
    p = taste.get(("field", field), p)
    if ("pair", field, angle) in taste:
        p = taste[("pair", field, angle)]
    return p


def read_set(conn, one, now, rng, taste_for_set):
    """The owner reads a set: impressions for all, opens and dwell for some, ratings for some."""
    for item in one["items"]:
        discovery = store.get_discovery(conn, item["discovery_id"])
        p = liked_probability(discovery["field"], discovery["angle"], taste_for_set)
        store.add_event(conn, discovery["id"], "impression", now)
        opened = rng.random() < 0.35 + 0.55 * p
        if not opened:
            continue
        store.mark_opened(conn, discovery["id"], now)
        store.add_event(conn, discovery["id"], "open", now)
        dwell = 6 * 60 * (0.9 if rng.random() < p else 0.05)
        store.add_event(conn, discovery["id"], "dwell", now, value=dwell, ref="sections=5/5" if dwell > 100 else "sections=1/5")
        if rng.random() < 0.55:
            roll = rng.random()
            interest = ("very" if rng.random() < 0.5 else "interesting") if roll < p else ("neutral" if rng.random() < 0.5 else "not")
            store.set_feedback(conn, discovery["id"], now, interest=interest)
    conn.commit()


# The main profile the simulated owner starts with: three prioritised spaces, which seed three established fields
# (mathematics, computing, AI and minds). Everything else starts unknown, as on the first day of real use.
START_WEIGHTS = {"mathematics": 1.5, "software": 1.5, "ai": 1.5}


def run_simulation(tastes_by_set, seed=5, sets_count=SETS, weights=START_WEIGHTS):
    """`tastes_by_set(i)` returns the hidden taste at set i. Returns the stored sets as dicts with their discoveries' fields and angles."""
    conn = make_db()
    build_pool(conn)
    if weights:
        for slug, weight in weights.items():
            conn.execute("UPDATE domains SET weight = ? WHERE slug = ?", (weight, slug))
        conn.commit()
    rng = random.Random(seed)
    out = []
    now = NOW
    for index in range(sets_count):
        now = NOW + STEP * index
        state = model.profile_for(conn, CONFIG, now)  # what the model believed when this set was composed
        one = sets.new_set(conn, CONFIG, now, seed=1000 + index, enforce_allowance=False)
        assert one is not None, f"the pool ran dry at set {index}"
        rows = []
        for item in one["items"]:
            d = store.get_discovery(conn, item["discovery_id"])
            rows.append({"id": d["id"], "field": d["field"], "angle": d["angle"], "themes": d["themes"], "dimension": item["dimension"], "key": store.get_concept(conn, d["concept_id"])["key"]})
        out.append({"id": one["id"], "rows": rows, "plan": one["plan"], "partial": one["partial"], "established": state.established_fields(),
                    "emerging": {slug for slug, f in state.fields.items() if f.emerging}})
        read_set(conn, one, now, rng, tastes_by_set(index))
    return conn, out, now


def share(sets_slice, predicate):
    rows = [r for s in sets_slice for r in s["rows"]]
    return sum(1 for r in rows if predicate(r)) / max(1, len(rows))


@pytest.fixture(scope="module")
def neutral_run():
    return run_simulation(lambda i: {"base": 0.45})


@pytest.fixture(scope="module")
def learning_run():
    return run_simulation(lambda i: {"base": 0.2, ("field", "history-of-science"): 0.3, ("pair", "history-of-science", "story"): 0.97})


@pytest.fixture(scope="module")
def emerging_run():
    return run_simulation(lambda i: {"base": 0.25, ("field", "economics"): 0.95 if i >= 10 else 0.25})


@pytest.fixture(scope="module")
def changing_run():
    return run_simulation(lambda i: {"base": 0.25, ("field", "physics"): 0.95 if i < 20 else 0.1})


# ---------- it learns ----------


def test_it_learns_what_the_owner_loves(learning_run):
    _, history, _ = learning_run
    pair = lambda r: r["field"] == "history-of-science" and r["angle"] == "story"
    baseline = share(history[:4], pair)
    later = share(history[11:15], pair)
    assert later >= 2 * max(baseline, 0.02), (baseline, later)


def test_a_loved_field_grows_beyond_what_chance_would_give(learning_run):
    _, history, _ = learning_run
    field_share = share(history[10:], lambda r: r["field"] == "history-of-science")
    assert field_share > 2 / len(FIELD_SLUGS)  # more than double the uniform share of one field in 23


# ---------- an emerging interest ----------


def test_a_new_love_is_recognised_and_then_shown_in_familiar_and_next_door_slots(emerging_run):
    conn, history, now = emerging_run
    assert "economics" not in history[9]["established"]  # not an interest before the owner started loving it
    assert "economics" in history[25]["established"], "economics should be established by set 25"
    assert any("economics" in one["emerging"] for one in history[10:26])  # and PIA noticed it was new
    later = [r for s in history[25:] for r in s["rows"] if r["field"] == "economics"]
    assert later and all(r["dimension"] in ("familiar", "adjacent") for r in later)


# ---------- changing taste ----------


def test_when_taste_changes_the_old_field_fades(changing_run):
    _, history, _ = changing_run
    pf = lambda r: r["field"] == "physics"
    peak = share(history[10:20], pf)
    after = share(history[30:], pf)
    assert peak > 0 and after <= 0.6 * peak, (peak, after)


# ---------- no echo chamber, no repeats, bounds ----------


@pytest.mark.parametrize("run", ["neutral_run", "learning_run", "emerging_run", "changing_run"])
def test_every_balanced_set_has_far_afield_slots_and_the_mix_is_bounded(run, request):
    _, history, _ = request.getfixturevalue(run)
    for index, one in enumerate(history):
        mix = Counter(r["dimension"] for r in one["rows"])
        assert len(one["rows"]) == 8 and not one["partial"], index
        assert mix["unexpected"] >= 2, (index, dict(mix))
        assert max(Counter(r["field"] for r in one["rows"]).values()) <= 2, index
        assert max(Counter(r["angle"] for r in one["rows"]).values()) <= 3, index


@pytest.mark.parametrize("run", ["neutral_run", "learning_run", "emerging_run", "changing_run"])
def test_no_concept_repeats_and_no_theme_repeats_within_a_set(run, request):
    _, history, _ = request.getfixturevalue(run)
    keys = [r["key"] for one in history for r in one["rows"]]
    assert len(keys) == len(set(keys)) == SETS * 8
    for one in history:
        themes = [t for r in one["rows"] for t in r["themes"]]
        assert len(themes) == len(set(themes))


@pytest.mark.parametrize("run", ["neutral_run", "learning_run", "emerging_run", "changing_run"])
def test_far_afield_reaches_most_fields_and_no_field_dominates_it(run, request):
    _, history, _ = request.getfixturevalue(run)
    far = [r["field"] for one in history for r in one["rows"] if r["dimension"] == "unexpected"]
    assert max(Counter(far).values()) / len(far) <= 0.20, Counter(far).most_common(3)
    assert len(set(far)) >= 12, len(set(far))
    seen = {r["field"] for one in history for r in one["rows"]}
    assert len(seen) >= 18, len(seen)


def test_the_whole_run_is_deterministic():
    _, first, _ = run_simulation(lambda i: {"base": 0.45}, sets_count=6)
    _, second, _ = run_simulation(lambda i: {"base": 0.45}, sets_count=6)
    assert [[r["id"] for r in s["rows"]] for s in first] == [[r["id"] for r in s["rows"]] for s in second]


def test_ignoring_cards_does_not_remove_a_field_from_future_sets():
    conn = make_db()
    build_pool(conn)
    seen = Counter()
    for index in range(20):
        now = NOW + STEP * index
        one = sets.new_set(conn, CONFIG, now, seed=index, enforce_allowance=False)
        for item in one["items"]:
            store.add_event(conn, item["discovery_id"], "impression", now)  # always shown, never opened: pure ignoring
            seen[store.get_discovery(conn, item["discovery_id"])["field"]] += 1
        conn.commit()
    assert len(seen) >= 18  # not engaging is not disliking: nothing collapses into a few fields


def test_the_recorded_plan_explains_each_set(neutral_run):
    _, history, _ = neutral_run
    plan = history[0]["plan"]
    assert plan["exploration"] == "balanced" and plan["target"] == {"familiar": 3, "adjacent": 3, "unexpected": 2} and plan["seed"] == 1000
    assert json.dumps(plan)
