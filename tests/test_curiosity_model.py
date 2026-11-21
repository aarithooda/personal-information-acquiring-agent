"""The interest model: priors, evidence, decay, states, difficulty, dimensions (docs/curiosity/PLAN.md, 8.1, 8.2, 9, 15 M5)."""

import random
from datetime import timedelta

import pytest

from pia.curiosity import fields, model, store
from pia.store import db
from tests.platform_helpers import NOW, make_db
from tests.test_curiosity_store import concept, discovery_data

CONFIG = fields.load()


def disc(field="linguistics", fields_=(), angle="idea", themes=(), minutes=6):
    return {"field": field, "fields": list(fields_), "angle": angle, "themes": list(themes), "minutes": minutes, "level": 3, "created_at": NOW.isoformat()}


def inputs(discoveries, feedback=None, events=None, prefs=None, weights=None, rated=None, start_level=3):
    return model.ProfileInputs(discoveries=discoveries, feedback=feedback or {}, events=events or [], prefs=prefs or {}, domain_weights=weights or {},
                               rated_domains=rated or set(), start_level=start_level)


def fb(interest=None, difficulty=None, ago=0.0):
    return {"interest": interest, "difficulty": difficulty, "updated_at": (NOW - timedelta(days=ago)).isoformat()}


def ev(did, kind, ago=0.0, value=0.0, ref=""):
    return {"discovery_id": did, "kind": kind, "value": value, "ref": ref, "created_at": (NOW - timedelta(days=ago)).isoformat()}


def build(inp):
    return model.build_profile(CONFIG, inp, NOW)


def arm(profile, slug):
    return profile.fields[slug].alpha, profile.fields[slug].beta


# an unlinked field (prior 1.5, 1.5), a linked one, and neighbours, for the tests below
UNLINKED = "linguistics"
assert not CONFIG.fields[UNLINKED].domains


# ---------- priors from the main profile ----------


def test_priors_follow_the_main_profile_read_only():
    weights = {"mathematics": 1.5, "physics": 1.0, "space": 0.0, "economics": 1.0}
    profile = build(inputs({}, weights=weights))
    assert arm(profile, "mathematics") == (4.0, 2.0) and profile.fields["mathematics"].established and profile.fields["mathematics"].prior_established
    assert arm(profile, "physics") == (2.0, 1.6) and not profile.fields["physics"].established  # linked, normal weight: 0.56, not yet established
    assert arm(profile, "astronomy") == (1.0, 2.0) and not profile.fields["astronomy"].established  # its space is hidden
    assert arm(profile, UNLINKED) == (1.5, 1.5)
    assert profile.fields["mathematics"].state == "established" and profile.fields["physics"].state == "exploring"


def test_a_space_holding_a_highly_rated_topic_establishes_the_field_on_day_one():
    profile = build(inputs({}, weights={"physics": 1.0}, rated={"physics"}))
    assert profile.fields["physics"].established


def test_owner_preferences_adjust_the_prior_and_muting_excludes_the_field():
    profile = build(inputs({}, prefs={UNLINKED: "more", "philosophy": "less", "chemistry": "muted"}))
    assert arm(profile, UNLINKED) == (3.5, 1.5) and arm(profile, "philosophy") == (1.5, 3.5)
    assert profile.fields["chemistry"].muted and not profile.fields["chemistry"].established and profile.fields["chemistry"].state == "muted"
    assert profile.dimension(disc("chemistry")) is None
    assert profile.fields[UNLINKED].evidence == 0  # a preference is not evidence


# ---------- explicit ratings and how they spread ----------


@pytest.mark.parametrize("interest,da,db", [("very", 2.5, 0), ("interesting", 1.5, 0), ("neutral", 0.5, 0.5), ("not", 0, 2.0), ("knew", 0.5, 0)])
def test_each_rating_adds_its_weight_to_the_primary_field(interest, da, db):
    profile = build(inputs({1: disc(UNLINKED)}, feedback={1: fb(interest)}))
    alpha, beta = arm(profile, UNLINKED)
    assert alpha == pytest.approx(1.5 + da) and beta == pytest.approx(1.5 + db)


def test_evidence_spreads_to_secondary_fields_the_angle_and_themes_with_their_weights():
    profile = build(inputs({1: disc(UNLINKED, fields_=("philosophy", "psychology"), angle="puzzle", themes=("game-theory", "paradox"))}, feedback={1: fb("very")}))
    assert arm(profile, "philosophy")[0] == pytest.approx(1.5 + 2.5 * 0.4) and arm(profile, "psychology")[0] == pytest.approx(1.5 + 2.5 * 0.4)
    assert profile.angles["puzzle"].alpha == pytest.approx(1 + 2.5 * 0.6) and profile.angles["idea"].alpha == 1.0
    assert profile.themes["game-theory"].alpha == pytest.approx(1 + 2.5 * 0.8) and profile.themes["paradox"].alpha == pytest.approx(3.0)


def test_evidence_fades_with_a_120_day_half_life_and_priors_never_do():
    young = arm(build(inputs({1: disc(UNLINKED)}, feedback={1: fb("very", ago=0)})), UNLINKED)[0]
    half = arm(build(inputs({1: disc(UNLINKED)}, feedback={1: fb("very", ago=120)})), UNLINKED)[0]
    quarter = arm(build(inputs({1: disc(UNLINKED)}, feedback={1: fb("very", ago=240)})), UNLINKED)[0]
    assert young - 1.5 == pytest.approx(2.5) and half - 1.5 == pytest.approx(1.25) and quarter - 1.5 == pytest.approx(0.625)
    ancient = build(inputs({1: disc(UNLINKED)}, feedback={1: fb("very", ago=4000)}, weights={}))
    assert arm(ancient, UNLINKED)[0] == pytest.approx(1.5, abs=1e-6)  # the prior stays
    prior = build(inputs({}, weights={"mathematics": 1.5}))
    assert arm(prior, "mathematics") == (4.0, 2.0)


def test_a_year_old_phase_has_a_sixteenth_of_its_weight_so_taste_can_change():
    # 480 days = four half-lives
    old = build(inputs({1: disc(UNLINKED)}, feedback={1: fb("very", ago=480)}))
    assert arm(old, UNLINKED)[0] - 1.5 == pytest.approx(2.5 / 16)


# ---------- implicit behaviour ----------


def derived(events, discovery=None, feedback=None):
    return [(name, da, db) for name, _, da, db, _ in model.derive_signals(CONFIG, discovery or disc(UNLINKED), feedback, events)]


def test_opening_alone_is_a_small_nudge_and_not_proof_of_liking():
    assert derived([ev(1, "open")]) == [("open", 0.15, 0.0)]
    assert derived([]) == []


def test_an_engaged_read_needs_enough_active_time_and_enough_of_the_article():
    base = [ev(1, "open")]
    expected = 6 * 60  # a six-minute discovery
    thorough = derived(base + [ev(1, "dwell", value=0.4 * expected + 5, ref="sections=4/5")])
    assert ("read", 0.6, 0.0) in thorough and not any(n == "deep_read" for n, _, _ in thorough)
    assert not any(n == "read" for n, _, _ in derived(base + [ev(1, "dwell", value=0.4 * expected - 20, ref="sections=5/5")]))  # too short
    assert not any(n == "read" for n, _, _ in derived(base + [ev(1, "dwell", value=300, ref="sections=2/5")]))  # skimmed: too little of it reached
    short = disc(UNLINKED, minutes=1)  # a one-minute piece: the floor is 45 seconds
    assert any(n == "read" for n, _, _ in derived(base + [ev(1, "dwell", value=46, ref="sections=3/3")], discovery=short))
    assert not any(n == "read" for n, _, _ in derived(base + [ev(1, "dwell", value=40, ref="sections=3/3")], discovery=short))


def test_a_deep_read_adds_to_the_engaged_read_and_dwell_events_accumulate_across_visits():
    expected = 6 * 60
    got = derived([ev(1, "open"), ev(1, "dwell", value=expected, ref="sections=5/5"), ev(1, "dwell", value=expected * 0.6, ref="sections=5/5")])
    assert ("read", 0.6, 0.0) in got and ("deep_read", 0.3, 0.0) in got


def test_a_bounce_is_a_weak_negative_only_when_opened_briefly_and_unrated():
    assert ("bounce", 0.0, 0.15) in derived([ev(1, "open"), ev(1, "dwell", value=6, ref="sections=1/5")])
    assert not any(n == "bounce" for n, _, _ in derived([ev(1, "dwell", value=6, ref="sections=1/5")]))  # never opened
    assert not any(n == "bounce" for n, _, _ in derived([ev(1, "open"), ev(1, "dwell", value=6, ref="sections=1/5")], feedback=fb("interesting")))
    assert not any(n == "bounce" for n, _, _ in derived([ev(1, "open"), ev(1, "dwell", value=40, ref="sections=1/5")]))  # 40 s is not a bounce


def test_a_revisit_needs_six_hours_and_counts_once_a_day():
    first = ev(1, "open", ago=3.0)
    soon = ev(1, "open", ago=3.0 - 2 / 24)
    later_a = ev(1, "open", ago=1.0)
    later_b = ev(1, "open", ago=1.0 - 1 / 24)
    assert not any(n == "revisit" for n, _, _ in derived([first, soon]))
    got = derived([first, later_a, later_b])
    assert [n for n, _, _ in got].count("revisit") == 1 and ("revisit", 0.5, 0.0) in got


def test_save_counts_until_it_is_undone_and_a_source_click_counts_once():
    assert ("save", 1.0, 0.0) in derived([ev(1, "open"), ev(1, "save")])
    assert not any(n == "save" for n, _, _ in derived([ev(1, "open"), ev(1, "save", ago=1), ev(1, "unsave")]))
    assert ("save", 1.0, 0.0) in derived([ev(1, "save", ago=2), ev(1, "unsave", ago=1), ev(1, "save")])
    clicks = derived([ev(1, "source_click"), ev(1, "source_click"), ev(1, "source_click")])
    assert [n for n, _, _ in clicks].count("source_click") == 1 and ("source_click", 0.3, 0.0) in clicks


def test_related_clicks_credit_the_source_field_and_the_target_field():
    profile = build(inputs({1: disc(UNLINKED)}, events=[ev(1, "related_click", ref="field:philosophy"), ev(1, "explore_next", ref="field:philosophy")]))
    assert arm(profile, UNLINKED)[0] == pytest.approx(1.5 + 0.8)  # one target counted once, even asked twice
    assert arm(profile, "philosophy")[0] == pytest.approx(1.5 + 0.4)


def test_an_explicit_rating_halves_the_implicit_evidence_for_that_discovery():
    events = [ev(1, "open"), ev(1, "dwell", value=400, ref="sections=5/5"), ev(1, "save")]
    plain = build(inputs({1: disc(UNLINKED)}, events=events))
    rated = build(inputs({1: disc(UNLINKED)}, events=events, feedback={1: fb("interesting")}))
    implicit_plain = arm(plain, UNLINKED)[0] - 1.5
    implicit_rated = arm(rated, UNLINKED)[0] - 1.5 - 1.5  # minus the rating itself
    assert implicit_plain == pytest.approx(0.15 + 0.6 + 1.0) and implicit_rated == pytest.approx(implicit_plain / 2)


def test_ignoring_fifty_cards_moves_a_field_less_than_one_not_interested():
    ignored = {n: disc(UNLINKED) for n in range(50)}
    events = [ev(n, "impression", ago=n * 0.2) for n in range(50)]
    after_ignoring = build(inputs(ignored, events=events))
    after_one_no = build(inputs({1: disc(UNLINKED)}, feedback={1: fb("not")}))
    moved_ignoring = 0.5 - after_ignoring.fields[UNLINKED].mean
    moved_no = 0.5 - after_one_no.fields[UNLINKED].mean
    assert 0 < moved_ignoring < moved_no
    assert arm(after_ignoring, UNLINKED)[1] - 1.5 <= 0.3 + 1e-9  # the per-field cap


def test_impressions_on_opened_or_rated_discoveries_add_nothing():
    events = [ev(1, "impression", ago=1), ev(1, "open", ago=1), ev(2, "impression", ago=1)]
    profile = build(inputs({1: disc(UNLINKED), 2: disc(UNLINKED)}, events=events, feedback={2: fb("interesting")}))
    assert arm(profile, UNLINKED)[1] == pytest.approx(1.5)


def test_impression_evidence_is_capped_per_30_day_window_not_forever():
    events = [ev(n, "impression", ago=300 - n * 5) for n in range(60)]  # spread over a year
    profile = build(inputs({n: disc(UNLINKED) for n in range(60)}, events=events))
    assert arm(profile, UNLINKED)[1] - 1.5 > 0.0


# ---------- undo exactness (against a real database) ----------


def snapshot(profile):
    return ({s: (round(f.alpha, 12), round(f.beta, 12)) for s, f in profile.fields.items()}, {s: (round(a.alpha, 12), round(a.beta, 12)) for s, a in profile.angles.items()},
            {s: (round(a.alpha, 12), round(a.beta, 12)) for s, a in profile.themes.items()}, {s: profile.level_for(s) for s in profile.fields})


def seeded_db():
    conn = make_db()
    ids = []
    for n, (field, angle, themes) in enumerate([("linguistics", "puzzle", ["syntax", "paradox"]), ("physics", "story", ["optics"]), ("economics", "idea", ["trade", "paradox"])]):
        cid = concept(conn, key=f"wd:Q{n + 1}", title=f"Idea {n}", field=field)
        ids.append(store.create_discovery(conn, cid, discovery_data(title=f"Idea {n}", field=field, angle=angle, themes=themes, fields=["philosophy"]), [], NOW))
    return conn, ids


def test_rating_then_clearing_leaves_the_profile_exactly_as_it_was():
    conn, ids = seeded_db()
    before = snapshot(model.profile_for(conn, CONFIG, NOW))
    store.set_feedback(conn, ids[0], NOW, interest="very", difficulty="hard")
    during = snapshot(model.profile_for(conn, CONFIG, NOW))
    assert during != before
    store.set_feedback(conn, ids[0], NOW, clear_interest=True, clear_difficulty=True)
    assert snapshot(model.profile_for(conn, CONFIG, NOW)) == before


def test_changing_a_rating_replaces_the_old_one_with_no_residue():
    conn, ids = seeded_db()
    store.set_feedback(conn, ids[1], NOW, interest="very")
    store.set_feedback(conn, ids[1], NOW, interest="not")
    changed = snapshot(model.profile_for(conn, CONFIG, NOW))
    conn2, ids2 = seeded_db()
    store.set_feedback(conn2, ids2[1], NOW, interest="not")
    assert changed == snapshot(model.profile_for(conn2, CONFIG, NOW))


def test_saving_then_unsaving_is_undone_exactly():
    conn, ids = seeded_db()
    before = snapshot(model.profile_for(conn, CONFIG, NOW))
    store.add_event(conn, ids[2], "save", NOW)
    store.add_event(conn, ids[2], "unsave", NOW + timedelta(seconds=5))
    assert snapshot(model.profile_for(conn, CONFIG, NOW + timedelta(seconds=10))) == before


def test_resetting_learning_clears_ratings_and_behaviour_but_keeps_the_owners_field_choices():
    conn, ids = seeded_db()
    pristine = snapshot(model.profile_for(conn, CONFIG, NOW))
    store.set_field_pref(conn, "chemistry", "muted", NOW)
    store.set_feedback(conn, ids[0], NOW, interest="very")
    store.add_event(conn, ids[0], "open", NOW)
    store.clear_all_feedback(conn)
    store.clear_learning_events(conn)
    profile = model.profile_for(conn, CONFIG, NOW)
    assert profile.fields["chemistry"].muted and snapshot(profile)[0]["linguistics"] == pristine[0]["linguistics"]


# ---------- states ----------


def test_a_field_becomes_established_with_enough_positive_evidence_and_loses_it_with_negative():
    three = {n: disc(UNLINKED) for n in range(3)}
    liked = build(inputs(three, feedback={n: fb("interesting") for n in range(3)}))
    assert liked.fields[UNLINKED].established and liked.fields[UNLINKED].evidence >= 3
    one = build(inputs({1: disc(UNLINKED)}, feedback={1: fb("interesting")}))
    assert not one.fields[UNLINKED].established  # mean 0.75 but only 1.5 of evidence
    soured = build(inputs({**three, 3: disc(UNLINKED), 4: disc(UNLINKED)}, feedback={0: fb("interesting"), 1: fb("interesting"), 2: fb("interesting"), 3: fb("not"), 4: fb("not")}))
    assert soured.fields["linguistics"].mean < 0.6 and not soured.fields["linguistics"].established


def test_a_seeded_field_stays_established_until_its_mean_falls_below_the_threshold():
    profile = build(inputs({1: disc("mathematics")}, feedback={1: fb("not")}, weights={"mathematics": 1.5}))
    assert profile.fields["mathematics"].mean == pytest.approx(4 / 8) and not profile.fields["mathematics"].established


def test_an_unseeded_field_with_three_recent_positives_is_emerging():
    discs = {n: disc(UNLINKED) for n in range(3)}
    emerging = build(inputs(discs, feedback={n: fb("very", ago=5 + n) for n in range(3)}))
    assert emerging.fields[UNLINKED].emerging and emerging.fields[UNLINKED].state == "emerging" and emerging.positives[UNLINKED] == 3
    stale = build(inputs(discs, feedback={n: fb("very", ago=70 + n) for n in range(3)}))
    assert stale.fields[UNLINKED].established and not stale.fields[UNLINKED].emerging
    seeded = build(inputs({n: disc("mathematics") for n in range(3)}, feedback={n: fb("very", ago=5) for n in range(3)}, weights={"mathematics": 1.5}))
    assert not seeded.fields["mathematics"].emerging  # it was established on day one


# ---------- difficulty and popularity ----------


def test_the_target_level_starts_at_three_and_moves_with_difficulty_feedback():
    assert build(inputs({})).level_for("physics") == 3
    assert build(inputs({1: disc("physics")}, feedback={1: fb(difficulty="easy")})).level_for("physics") == 4
    assert build(inputs({1: disc("physics"), 2: disc("physics")}, feedback={1: fb(difficulty="hard"), 2: fb(difficulty="hard")})).level_for("physics") == 2
    one_hard = build(inputs({1: disc("physics")}, feedback={1: fb(difficulty="hard")}))
    assert one_hard.level_for("physics") == 2 and one_hard.level_for("chemistry") == 3  # per field; 2.5 rounds to even
    assert build(inputs({}, start_level=5)).level_for("physics") == 5
    many = {n: disc("physics") for n in range(12)}
    assert build(inputs(many, feedback={n: fb(difficulty="easy") for n in many})).level_for("physics") == 5  # clamped


def test_already_knew_this_raises_difficulty_gently_and_difficulty_decays():
    two = build(inputs({1: disc("physics"), 2: disc("physics")}, feedback={1: fb("knew"), 2: fb("knew")}))
    assert two.level_for("physics") == 4  # 3 + 0.25 x 2 = 3.5, rounded to even
    old = build(inputs({1: disc("physics")}, feedback={1: fb(difficulty="easy", ago=1000)}))
    assert old.level_for("physics") == 3


def test_knew_this_twice_in_a_field_turns_on_the_popularity_penalty():
    one = build(inputs({1: disc("physics")}, feedback={1: fb("knew")}))
    two = build(inputs({1: disc("physics"), 2: disc("physics")}, feedback={1: fb("knew"), 2: fb("knew")}))
    assert not one.penalise_popular("physics") and two.penalise_popular("physics") and not two.penalise_popular("chemistry")


def test_the_difficulty_target_is_used_by_the_writer_through_level_for():
    profile = build(inputs({1: disc("physics")}, feedback={1: fb(difficulty="easy")}))
    assert 1 <= profile.level_for("physics") <= 5 and isinstance(profile.level_for("physics"), int)


# ---------- dimensions ----------


def test_dimension_is_familiar_for_an_established_field_and_unexpected_for_a_stranger():
    profile = build(inputs({}, weights={"mathematics": 1.5}))
    assert profile.dimension(disc("mathematics")) == "familiar"
    assert profile.dimension(disc("exploration")) == "unexpected"


def test_dimension_is_next_door_through_a_secondary_field_a_liked_theme_or_a_configured_neighbour():
    profile = build(inputs({n: disc("physics", themes=("optics",)) for n in range(2)}, feedback={0: fb("very"), 1: fb("very")}, weights={"mathematics": 1.5}))
    assert profile.dimension(disc("exploration", fields_=("mathematics",))) == "adjacent"  # a secondary field is established
    assert profile.dimension(disc("exploration", themes=("optics",))) == "adjacent"  # a theme the owner liked
    assert profile.dimension(disc("computing")) == "adjacent"  # computing is a configured neighbour of mathematics
    assert profile.dimension(disc("exploration", themes=("unseen",))) == "unexpected"
    assert profile.related_established_theme(disc("exploration", themes=("optics",))) == "optics"


def test_the_meaning_of_far_afield_follows_the_owner_as_taste_grows():
    before = build(inputs({}))
    assert before.dimension(disc(UNLINKED)) == "unexpected"
    liked = build(inputs({n: disc(UNLINKED) for n in range(3)}, feedback={n: fb("very") for n in range(3)}))
    assert liked.dimension(disc(UNLINKED)) == "familiar"  # no stored label: the same discovery changes dimension


def test_a_weakly_liked_theme_does_not_make_a_discovery_next_door():
    profile = build(inputs({1: disc("physics", themes=("optics",))}, feedback={1: fb("neutral")}))
    assert profile.dimension(disc("exploration", themes=("optics",))) == "unexpected"


# ---------- sampling ----------


def test_thompson_samples_are_in_range_and_repeatable_with_a_seeded_generator():
    profile = build(inputs({}, weights={"mathematics": 1.5}))
    draws = [profile.sample_field(random.Random(7), "mathematics") for _ in range(2)]
    assert draws[0] == draws[1] and 0 < draws[0] < 1
    rng = random.Random(1)
    means = sum(profile.sample_field(rng, "mathematics") for _ in range(400)) / 400
    assert abs(means - profile.fields["mathematics"].mean) < 0.05
    assert 0 < profile.sample_angle(random.Random(2), "puzzle") < 1 and profile.sample_angle(random.Random(2), "no-such-angle") == 0.5


def test_uncertainty_shrinks_as_evidence_accumulates():
    few = build(inputs({1: disc(UNLINKED)}, feedback={1: fb("very")})).fields[UNLINKED].uncertainty
    many = build(inputs({n: disc(UNLINKED) for n in range(10)}, feedback={n: fb("very") for n in range(10)})).fields[UNLINKED].uncertainty
    assert many < few


def test_the_top_angles_and_themes_only_include_those_with_evidence():
    profile = build(inputs({1: disc(UNLINKED, angle="puzzle", themes=("syntax",))}, feedback={1: fb("very")}))
    assert [a for a, _ in profile.top_angles()] == ["puzzle"] and [t for t, _ in profile.top_themes()] == ["syntax"]


# ---------- rating satisfaction for the adaptive mix ----------


def test_dimension_satisfaction_scores_ratings_and_excludes_already_knew_this():
    got = model.dimension_satisfaction([("familiar", "very"), ("familiar", "not"), ("adjacent", "interesting"), ("adjacent", "knew"), ("unexpected", "neutral")])
    assert got["familiar"] == (0.5, 2) and got["adjacent"] == (0.75, 1) and got["unexpected"] == (0.4, 1)


# ---------- reading the database ----------


def test_priors_are_read_from_the_main_profile_without_changing_it():
    conn, ids = seeded_db()
    conn.execute("UPDATE domains SET weight = 1.5 WHERE slug = 'mathematics'")
    conn.execute("UPDATE topics SET level = 2 WHERE slug = (SELECT slug FROM topics WHERE domain_id = (SELECT id FROM domains WHERE slug = 'physics') LIMIT 1)")
    conn.commit()
    tables = ("domains", "topics", "items", "feedback", "events")
    before = {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1")] for t in tables}
    profile = model.profile_for(conn, CONFIG, NOW)
    assert profile.fields["mathematics"].established
    assert {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1")] for t in tables} == before


def test_the_start_level_setting_is_honoured():
    conn, _ = seeded_db()
    store.put_setting(conn, "start_level", 2)
    assert model.profile_for(conn, CONFIG, NOW).level_for("physics") == 2


def test_db_helpers_are_importable_without_touching_the_database_in_pure_tests():
    assert db.parse_ts(NOW.isoformat()) == NOW
