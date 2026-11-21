"""The composer, sets and the daily allowance (docs/curiosity/PLAN.md, 3.2, 8.3, 8.5, 15 M6)."""

import random
from datetime import timedelta

import pytest

from pia.curiosity import compose, fields, model, sets, store
from tests.platform_helpers import NOW, make_db
from tests.test_curiosity_model import fb, inputs
from tests.test_curiosity_store import concept, discovery_data

CONFIG = fields.load()


def uniq(n: int) -> str:
    """A distinct made-up word per number, so synthetic ideas never look alike to the near-duplicate check."""
    letters, out = "abcdefghijklmnopqrstuvwxyz", ""
    for _ in range(7):
        n, r = divmod(n, 26)
        out += letters[r]
    return out


def entry(n, field="physics", angle=None, themes=None, score=0.8, level=3, views=3000, fields_=(), origin="pool", origin_ref=""):
    return {"id": n, "title": f"Title {n}", "central_idea": f"{uniq(n)} {uniq(n + 5000)} {uniq(n + 9000)}", "field": field, "fields": list(fields_),
            "angle": angle or CONFIG.angles[n % len(CONFIG.angles)], "themes": themes if themes is not None else [f"theme-{n}"], "level": level, "score": score, "concept_key": f"wd:Q{n}",
            "concept_quality": {"views30": views}, "concept_origin": origin, "concept_origin_ref": origin_ref}


def pool_across_fields(per_field=4, seed=0):
    rng = random.Random(seed)
    out = []
    for index, slug in enumerate(CONFIG.fields):
        for k in range(per_field):
            out.append(entry(index * 10 + k + 1, field=slug, angle=rng.choice(CONFIG.angles), score=0.6 + rng.random() * 0.3))
    return out


def prof(weights=None, **kw):
    return model.build_profile(CONFIG, inputs({}, weights=weights or {"mathematics": 1.5, "software": 1.5, "ai": 1.5}, **kw), NOW)


def run(pool, profile=None, exploration="balanced", history=None, seed=1):
    return compose.compose(pool, profile or prof(), CONFIG, exploration, history or compose.History(), random.Random(seed), seed=seed)


def disc_record(field, themes=(), angle="idea"):
    return {"field": field, "fields": [], "angle": angle, "themes": list(themes), "minutes": 6, "level": 3, "created_at": NOW.isoformat()}


# ---------- the mix ----------


def test_the_presets_give_the_planned_mixes_when_the_pool_allows():
    pool = pool_across_fields()
    for name, expected in (("comfort", {"familiar": 4, "adjacent": 3, "unexpected": 1}), ("balanced", {"familiar": 3, "adjacent": 3, "unexpected": 2}),
                           ("adventurous", {"familiar": 2, "adjacent": 3, "unexpected": 3})):
        result = run(pool, exploration=name)
        assert result.mix == expected and len(result.items) == 8 and not result.partial, name


def test_the_adaptive_shift_moves_at_most_one_slot_toward_the_dimension_that_rates_best():
    liked_far = [("unexpected", "very")] * 7 + [("familiar", "not")] * 7 + [("adjacent", "neutral")] * 6
    mix, note = compose.adaptive_mix(CONFIG, "balanced", liked_far)
    assert mix == {"familiar": 2, "adjacent": 3, "unexpected": 3} and "Familiar ground to Far afield" in note
    liked_home = [("familiar", "very")] * 7 + [("unexpected", "not")] * 7
    mix, _ = compose.adaptive_mix(CONFIG, "balanced", liked_home)
    assert mix == {"familiar": 3, "adjacent": 3, "unexpected": 2}  # Far afield may never drop below its floor of 2 in Balanced
    mix, _ = compose.adaptive_mix(CONFIG, "comfort", liked_home)
    assert mix == {"familiar": 4, "adjacent": 3, "unexpected": 1}  # and in Comfort the floor is 1


def test_the_shift_needs_enough_ratings_and_a_real_gap():
    few = [("unexpected", "very")] * 3 + [("familiar", "not")] * 3
    assert compose.adaptive_mix(CONFIG, "balanced", few)[1] == ""
    close = [("unexpected", "interesting")] * 7 + [("familiar", "interesting")] * 6 + [("familiar", "neutral")]
    assert compose.adaptive_mix(CONFIG, "balanced", close)[1] == ""
    assert compose.adaptive_mix(CONFIG, "balanced", [])[1] == ""


def test_already_knew_this_does_not_count_as_dissatisfaction_with_a_dimension():
    rated = [("unexpected", "knew")] * 10 + [("familiar", "very")] * 10
    assert compose.adaptive_mix(CONFIG, "balanced", rated)[1] == ""


# ---------- constraints ----------


def test_at_most_two_per_field_and_three_per_angle_and_never_a_shared_theme():
    pool = [entry(n, field="physics" if n < 30 else "mathematics", angle="story", themes=[f"t{n}", "shared"] if n % 3 == 0 else [f"t{n}"]) for n in range(1, 61)]
    result = run(pool, prof({"physics": 1.5, "mathematics": 1.5}))
    by_id = {d["id"]: d for d in pool}
    fields_ = [by_id[i["discovery_id"]]["field"] for i in result.items]
    angles = [by_id[i["discovery_id"]]["angle"] for i in result.items]
    themes = [t for i in result.items for t in by_id[i["discovery_id"]]["themes"]]
    assert max(fields_.count(f) for f in set(fields_)) <= 2 and max(angles.count(a) for a in set(angles)) <= 3 and len(themes) == len(set(themes))
    assert len(result.items) < 8 and result.partial  # only 2 + 2 fields and 3 stories can be chosen from this pool


def test_near_duplicate_ideas_are_never_in_one_set_nor_repeat_the_last_three_sets():
    assert compose.near_duplicate("Selfish routing and the paradox of added roads", "Why adding roads makes traffic worse: selfish routing paradox")
    assert not compose.near_duplicate("Selfish routing and the paradox of added roads", "The chemistry of Roman concrete and volcanic ash")
    a = entry(1, field="physics")
    a["central_idea"] = "Adding roads to a congested network makes every journey slower through selfish routing"
    b = entry(2, field="mathematics")
    b["central_idea"] = "Selfish routing means adding roads to a congested network makes every journey slower"
    rest = [entry(n, field=f) for n, f in zip(range(3, 9), list(CONFIG.fields)[3:9])]
    profile = prof({"physics": 1.5, "mathematics": 1.5})
    for seed in range(10):
        assert not {1, 2} <= {i["discovery_id"] for i in run([a, b] + rest, profile, seed=seed).items}
    history = compose.History(recent_ideas=[f"{a['title']} {a['central_idea']}"])
    for seed in range(10):
        assert not {1, 2} & {i["discovery_id"] for i in run([a, b] + rest, profile, history=history, seed=seed).items}


def test_concepts_already_shown_and_muted_fields_are_never_chosen():
    pool = pool_across_fields(per_field=3)
    history = compose.History(shown_keys={d["concept_key"] for d in pool if d["field"] == "physics"})
    profile = model.build_profile(CONFIG, inputs({}, prefs={"chemistry": "muted"}, weights={"mathematics": 1.5}), NOW)
    chosen = {i["discovery_id"] for i in run(pool, profile, history=history).items}
    fields_ = {d["field"] for d in pool if d["id"] in chosen}
    assert "physics" not in fields_ and "chemistry" not in fields_


def test_a_field_shown_in_the_previous_set_is_less_likely_to_lead_the_next():
    pool = pool_across_fields(per_field=1, seed=4)
    by_id = {d["id"]: d["field"] for d in pool}
    profile = prof({"physics": 1.5, "mathematics": 1.5, "software": 1.5})

    def count(history):
        return sum(by_id[i["discovery_id"]] == "physics" for seed in range(60) for i in run(pool, profile, history=history, seed=seed).items)

    assert count(compose.History(last_set_fields={"physics"})) <= count(compose.History())


# ---------- shortfalls and partial sets ----------


def test_a_dimension_that_cannot_be_filled_gives_its_slot_to_the_next_dimension():
    pool = [entry(n, field=f) for n, f in enumerate(["mathematics", "computing", "minds-machines", "physics", "strategy", "philosophy", "linguistics", "engineering", "neuroscience",
                                                    "psychology", "chemistry"], start=1)]
    result = run(pool)  # one discovery per field, so each dimension has few candidates
    assert result.plan["target"] == {"familiar": 3, "adjacent": 3, "unexpected": 2} and len(result.items) == 8 and sum(result.mix.values()) == 8


def test_a_pool_that_cannot_make_eight_gives_an_honest_partial_set_and_never_pads():
    result = run([entry(n, field=f) for n, f in enumerate(list(CONFIG.fields)[:5], start=1)])
    assert result.partial and len(result.items) == 5
    assert compose.compose([], prof(), CONFIG, "balanced", compose.History(), random.Random(1)).items == []


def test_far_afield_falls_back_to_the_least_known_fields_when_everything_looks_familiar():
    discs = {n: disc_record(slug) for n, slug in enumerate(list(CONFIG.fields) * 2)}  # two liked discoveries per field
    profile = model.build_profile(CONFIG, inputs(discs, feedback={n: fb("very") for n in discs}), NOW)
    assert len(profile.established_fields()) == len(CONFIG.fields)
    result = run(pool_across_fields(per_field=2), profile)
    assert result.mix["unexpected"] >= 2 and result.plan["far_fallbacks"] >= 2


# ---------- notes and order ----------


def test_the_margin_notes_say_why_in_plain_words():
    discs = {1: disc_record("mathematics", ["optics"], "puzzle"), 2: disc_record("mathematics", ["optics"], "puzzle")}
    profile = model.build_profile(CONFIG, inputs(discs, feedback={1: fb("very"), 2: fb("very")}, weights={"mathematics": 1.5}), NOW)
    history = compose.History(liked_titles={"optics": "The Antikythera mechanism"}, titles={7: "Braess's paradox"})
    assert compose.why(profile, CONFIG, entry(1, field="mathematics", themes=["optics"]), "familiar", history) == "Because you enjoyed “The Antikythera mechanism”"
    assert compose.why(profile, CONFIG, entry(2, field="mathematics", themes=["other"]), "familiar", history) == "In your field: Mathematics"
    bridge = entry(3, field="physics", origin="bridge", origin_ref="discovery:7")
    assert compose.why(profile, CONFIG, bridge, "adjacent", history) == "Connects to “Braess's paradox”"
    assert compose.why(profile, CONFIG, entry(4, field="computing"), "adjacent", history) == "Next door to Mathematics"
    assert compose.why(profile, CONFIG, entry(5, field="exploration"), "unexpected", history) == "Far afield: something new"


def test_an_emerging_field_is_named_as_one_the_owner_has_been_enjoying():
    discs = {n: disc_record("linguistics") for n in range(3)}
    profile = model.build_profile(CONFIG, inputs(discs, feedback={n: fb("very", ago=3) for n in range(3)}), NOW)
    assert compose.why(profile, CONFIG, entry(9, field="linguistics"), "familiar", compose.History()) == "You've been enjoying Language and writing"


def test_the_page_order_leads_with_the_best_and_interleaves_the_dimensions():
    result = run(pool_across_fields(per_field=3))
    dims = [i["dimension"] for i in result.items]
    assert result.items[0] is max(result.items, key=lambda i: i["score"])
    assert not any(a == b == c for a, b, c in zip(dims, dims[1:], dims[2:]))  # never three of a kind in a row


def test_the_popularity_penalty_steers_away_from_the_most_viewed_in_a_field_the_owner_already_knew():
    knew = {101: disc_record("physics"), 102: disc_record("physics")}
    profile = model.build_profile(CONFIG, inputs(knew, feedback={101: fb("knew"), 102: fb("knew")}, weights={"physics": 1.5}), NOW)
    assert profile.penalise_popular("physics")
    famous = entry(1, field="physics", views=900000, score=0.8)
    others = [entry(n, field="physics", views=3000 + n, score=0.8) for n in range(3, 12)]
    plain_profile = model.build_profile(CONFIG, inputs({}, weights={"physics": 1.5}), NOW)

    def wins(p):
        return sum(any(i["discovery_id"] == 1 for i in compose.compose([famous] + others, p, CONFIG, "balanced", compose.History(), random.Random(seed)).items) for seed in range(80))

    assert wins(profile) < wins(plain_profile)


def test_the_same_seed_gives_the_same_set_and_a_different_seed_a_different_one():
    pool = pool_across_fields()
    a = [i["discovery_id"] for i in run(pool, seed=3).items]
    assert a == [i["discovery_id"] for i in run(pool, seed=3).items]
    assert a != [i["discovery_id"] for i in run(pool, seed=99).items]


# ---------- sets in the database ----------


def fill_database(conn, count=40):
    ids = []
    for n in range(count):
        slug = list(CONFIG.fields)[n % len(CONFIG.fields)]
        cid = concept(conn, key=f"wd:Q{n + 1}", title=f"Idea {n}", field=slug)
        conn.execute("UPDATE cur_concepts SET score = 0.8, status = 'screened' WHERE id = ?", (cid,))
        data = discovery_data(title=f"Idea {n}", field=slug, themes=[f"unique-{n}"], angle=["story", "idea", "puzzle", "phenomenon"][n % 4], level=3)
        data["central_idea"] = f"{uniq(n)} {uniq(n + 5000)} unique"
        ids.append(store.create_discovery(conn, cid, data, [], NOW))
    conn.commit()
    return ids


def test_a_stored_set_marks_its_discoveries_shown_and_they_never_appear_again():
    conn = make_db()
    fill_database(conn)
    first = sets.new_set(conn, CONFIG, NOW, seed=1)
    assert len(first["items"]) == 8 and first["partial"] == 0 and first["plan"]["target"] == {"familiar": 3, "adjacent": 3, "unexpected": 2}
    shown = {i["discovery_id"] for i in first["items"]}
    second = sets.new_set(conn, CONFIG, NOW + timedelta(hours=1), seed=2)
    assert not shown & {i["discovery_id"] for i in second["items"]}
    assert len(store.ready_discoveries(conn)) == 24


def test_the_daily_allowance_is_enforced_and_resets_at_midnight_utc():
    conn = make_db()
    fill_database(conn, 60)
    for hour in range(3):
        sets.new_set(conn, CONFIG, NOW + timedelta(hours=hour))
    assert sets.sets_left(conn, NOW + timedelta(hours=4)) == 0
    with pytest.raises(sets.SetsExhausted):
        sets.new_set(conn, CONFIG, NOW + timedelta(hours=4))
    assert sets.sets_left(conn, NOW + timedelta(days=1)) == 3
    store.put_setting(conn, "sets_per_day", 5)
    assert sets.sets_left(conn, NOW + timedelta(hours=4)) == 2
    store.put_setting(conn, "sets_per_day", 99)  # never more than five
    assert sets.sets_left(conn, NOW + timedelta(days=1)) == 5


def test_an_empty_pool_stores_no_set_and_a_thin_pool_stores_a_partial_one():
    conn = make_db()
    assert sets.new_set(conn, CONFIG, NOW) is None and store.latest_set(conn) is None
    fill_database(conn, 3)
    thin = sets.new_set(conn, CONFIG, NOW)
    assert thin["partial"] == 1 and len(thin["items"]) == 3


def test_history_feeds_the_next_composition():
    conn = make_db()
    fill_database(conn, 40)
    first = sets.new_set(conn, CONFIG, NOW, seed=1)
    history = sets.gather_history(conn, store.ready_discoveries(conn), NOW)
    assert len(history.recent_ideas) == 8 and history.last_set_fields and sum(history.shown_30d.values()) == 8
    liked = first["items"][0]["discovery_id"]
    store.set_feedback(conn, liked, NOW, interest="very")
    history = sets.gather_history(conn, store.ready_discoveries(conn), NOW)
    assert history.rated == [(first["items"][0]["dimension"], "very")] and store.get_discovery(conn, liked)["themes"][0] in history.liked_titles


def test_cards_show_what_the_page_needs_and_hide_withdrawn_discoveries():
    conn = make_db()
    fill_database(conn, 12)
    one = sets.new_set(conn, CONFIG, NOW, seed=1)
    first = one["items"][0]["discovery_id"]
    store.set_saved(conn, first, True, NOW)
    store.mark_opened(conn, first, NOW)
    store.set_feedback(conn, first, NOW, interest="interesting")
    store.withdraw(conn, one["items"][1]["discovery_id"], "inaccurate")
    view = sets.set_view(conn, store.get_set(conn, one["id"]))
    assert len(view["cards"]) == len(one["items"]) - 1
    card = view["cards"][0]
    assert card["saved"] and card["opened"] and card["interest"] == "interesting" and card["why"] and card["dimension"] in ("familiar", "adjacent", "unexpected")
    assert {"title", "hook", "field", "angle", "level", "minutes", "position"} <= set(card) and sum(view["mix"].values()) == len(view["cards"])
