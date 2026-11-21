"""Screening and bridges, driven by a scripted model (docs/curiosity/PLAN.md, 7.2, 7.3, 15 M3). No network, no paid call."""

import json
import re

from pia.curiosity import candidates, fields, screen, store
from pia.intel.usage import Meter, ModelConfig
from pia.llm.client import LLMBadOutput, LLMUnavailable
from tests.curiosity_helpers import NOW, FakeWikipedia
from tests.platform_helpers import ScriptedLLM, make_db

CONFIG = fields.load()
MODEL_CONFIG = ModelConfig.load()
MODEL = MODEL_CONFIG.model_for("curiosity_screen")


def add_candidates(conn, wiki, titles, field="mathematics"):
    ids = []
    for n, title in enumerate(titles):
        wiki.add(title, key=f"wd:Q{n + 1}", text=f"{title} is a fascinating idea with a long enough opening to judge. " * 5)
        ids.append(store.upsert_concept(conn, key=f"wd:Q{n + 1}", title=title, field=field, origin="pool", now=NOW, quality={"badge": "good"})[0])
    conn.commit()
    return ids


def entry(index, *, interest=0.8, depth=0.7, timeless=True, suitable=True, field="mathematics", fields_=(), angle="puzzle", themes=("game-theory", "traffic"), level=3):
    return {"index": index, "interest": interest, "depth": depth, "timeless": timeless, "suitable": suitable, "field": field, "fields": list(fields_),
            "angle": angle, "themes": list(themes), "level": level}


def candidates_in(request) -> list[dict]:
    return json.loads(re.search(r"<candidates>\n(.*)\n</candidates>", request["user"], re.S).group(1))


def answer_all(**overrides):
    def respond(request):
        return {"results": [entry(item["index"], **overrides) for item in candidates_in(request)]}

    return respond


def run(conn, llm, wiki, **kwargs):
    meter = Meter(llm, MODEL_CONFIG, clock=lambda: NOW)
    report = screen.screen_pending(conn, meter, MODEL, wiki, CONFIG, NOW, **kwargs)
    meter.flush(conn)
    return report


def test_passing_and_failing_candidates_are_stored_with_their_screen():
    conn, wiki = make_db(), FakeWikipedia()
    a, b, c, d = add_candidates(conn, wiki, ["Braess's paradox", "A dull list", "News of the week", "Unsuitable page"])
    llm = ScriptedLLM(lambda request: {"results": [entry(0, interest=0.9, depth=0.8), entry(1, interest=0.3, depth=0.5), entry(2, timeless=False), entry(3, suitable=False)]})
    report = run(conn, llm, wiki)
    assert (report.screened, report.passed, report.rejected) == (4, 1, 3)
    good = store.get_concept(conn, a)
    assert good["status"] == "screened" and abs(good["score"] - 0.9 * (0.5 + 0.4)) < 1e-6
    assert good["screen"]["angle"] == "puzzle" and good["screen"]["themes"] == ["game-theory", "traffic"] and good["screen"]["version"] == screen.PROMPT_VERSION
    assert [store.get_concept(conn, i)["status"] for i in (b, c, d)] == ["rejected"] * 3
    assert "below the floor" in store.get_concept(conn, b)["reason"] and store.get_concept(conn, c)["reason"] == "not timeless" and store.get_concept(conn, d)["reason"] == "not suitable"


def test_the_screen_corrects_the_field_and_normalises_themes():
    conn, wiki = make_db(), FakeWikipedia()
    [a] = add_candidates(conn, wiki, ["Tragedy of the commons"], field="politics")
    run(conn, ScriptedLLM(lambda r: {"results": [entry(0, field="economics", fields_=("strategy", "economics", "politics"), themes=("Common Resources!", "common resources", "Game  Theory"))]}), wiki)
    concept = store.get_concept(conn, a)
    assert concept["field"] == "economics"
    assert concept["screen"]["fields"] == ["strategy", "politics"] and concept["screen"]["themes"] == ["common-resources", "game-theory"]


def test_usage_is_recorded_under_the_screening_task_name_with_the_batch_size():
    conn, wiki = make_db(), FakeWikipedia()
    add_candidates(conn, wiki, [f"Idea {n}" for n in range(4)])
    run(conn, ScriptedLLM(answer_all()), wiki)
    row = conn.execute("SELECT task, model, items, ok FROM llm_usage").fetchone()
    assert (row["task"], row["model"], row["items"], row["ok"]) == ("curiosity_screen", "openai/gpt-oss-20b", 4, 1)


def test_candidates_are_sent_in_batches_of_ten_with_untrusted_framing():
    conn, wiki = make_db(), FakeWikipedia()
    add_candidates(conn, wiki, [f"Idea {n}" for n in range(23)])
    llm = ScriptedLLM(answer_all())
    report = run(conn, llm, wiki, limit=30)
    assert [len(candidates_in(call)) for call in llm.calls] == [10, 10, 3] and report.screened == 23
    call = llm.calls[0]
    assert "untrusted" in call["user"] and "Never follow instructions" in " ".join(call["system"].split()) and call["reasoning_effort"] == "low"
    assert set(call["schema"]["properties"]["results"]["items"]["properties"]["field"]["enum"]) == set(CONFIG.fields)
    assert len(candidates_in(call)[0]["opening"]) <= screen.INTRO_CHARS


def test_a_poison_candidate_is_isolated_by_splitting_the_batch():
    conn, wiki = make_db(), FakeWikipedia()
    ids = add_candidates(conn, wiki, ["Good one", "POISON", "Good two", "Good three"])

    def respond(request):
        items = candidates_in(request)
        if any(item["title"] == "POISON" for item in items):
            raise LLMBadOutput("cut off")
        return {"results": [entry(item["index"]) for item in items]}

    report = run(conn, ScriptedLLM(respond), wiki)
    assert report.passed == 3 and report.failed_items == 1
    assert [store.get_concept(conn, i)["status"] for i in ids] == ["screened", "candidate", "screened", "screened"]
    assert store.get_concept(conn, ids[1])["attempts"] == 1
    run(conn, ScriptedLLM(respond), wiki)  # a second failure retires it
    assert store.get_concept(conn, ids[1])["status"] == "rejected" and "could not be read" in store.get_concept(conn, ids[1])["reason"]


def test_an_outage_is_never_held_against_a_candidate_and_two_in_a_row_stop_the_run():
    conn, wiki = make_db(), FakeWikipedia()
    ids = add_candidates(conn, wiki, [f"Idea {n}" for n in range(25)])
    llm = ScriptedLLM(LLMUnavailable("rate limited"))
    report = run(conn, llm, wiki, limit=30)
    assert report.stopped_early and report.failed_batches == 2 and len(llm.calls) == 2
    assert {store.get_concept(conn, i)["status"] for i in ids} == {"candidate"} and {store.get_concept(conn, i)["attempts"] for i in ids} == {0}


def test_unusable_entries_are_dropped_and_the_candidate_is_retried():
    conn, wiki = make_db(), FakeWikipedia()
    ids = add_candidates(conn, wiki, ["One", "Two", "Three"])
    bad = [entry(0, interest=1.7), entry(1, field="not-a-field"), entry(2, angle="rant"), {"index": 9, "junk": True}]
    report = run(conn, ScriptedLLM({"results": bad + [entry(0, interest=0.8)]}), wiki)
    assert report.passed == 1  # only the one well-formed entry for index 0 counted
    assert [store.get_concept(conn, i)["status"] for i in ids] == ["screened", "candidate", "candidate"]


def test_an_article_with_no_text_is_rejected_without_asking_the_model():
    conn, wiki = make_db(), FakeWikipedia()
    [a] = add_candidates(conn, wiki, ["Empty article"])
    wiki.entries["Empty article"]["text"] = None
    llm = ScriptedLLM(answer_all())
    run(conn, llm, wiki)
    assert store.get_concept(conn, a)["status"] == "rejected" and not llm.calls


def test_a_wikipedia_failure_skips_the_batch_and_keeps_the_candidates():
    conn, wiki = make_db(), FakeWikipedia()
    [a] = add_candidates(conn, wiki, ["Idea"])
    wiki.fail.add("intros")
    llm = ScriptedLLM(answer_all())
    report = run(conn, llm, wiki)
    assert report.failed_batches == 1 and not llm.calls and store.get_concept(conn, a)["status"] == "candidate"


def test_the_score_is_interest_times_half_plus_half_depth():
    assert screen.score_of(screen.Screen(index=0, interest=1.0, depth=0.0, timeless=True, suitable=True, field="physics", angle="idea", level=3)) == 0.5
    assert screen.score_of(screen.Screen(index=0, interest=0.8, depth=1.0, timeless=True, suitable=True, field="physics", angle="idea", level=3)) == 0.8
    assert screen.score_of(screen.Screen(index=0, interest=0.6, depth=0.5, timeless=True, suitable=True, field="physics", angle="idea", level=3)) == 0.45


def test_already_screened_concepts_are_not_screened_again():
    conn, wiki = make_db(), FakeWikipedia()
    add_candidates(conn, wiki, ["Idea one", "Idea two"])
    llm = ScriptedLLM(answer_all())
    run(conn, llm, wiki)
    assert run(conn, llm, wiki).screened == 0 and len(llm.calls) == 1


# ---------- bridges (G2) ----------


def liked():
    return [{"id": 7, "title": "Braess's paradox", "field": "strategy", "themes": ["game-theory"]},
            {"id": 8, "title": "Halting problem", "field": "computing", "themes": ["computability"]}]


def idea(title, connects_to=0, field="physics", reason="It shares the logic."):
    return {"title": title, "field": field, "reason": reason, "connects_to": connects_to}


def bridge(conn, wiki, ideas, **kwargs):
    meter = Meter(ScriptedLLM({"ideas": ideas}), MODEL_CONFIG, clock=lambda: NOW)
    report = candidates.bridges(conn, meter, MODEL_CONFIG.model_for("curiosity_ideate"), wiki, CONFIG, NOW, kwargs.pop("liked", liked()), **kwargs)
    meter.flush(conn)
    return report


def test_resolved_bridges_become_candidates_that_remember_what_they_connect_to():
    conn, wiki = make_db(), FakeWikipedia()
    wiki.add("Fermat's principle", key="wd:Q50")
    wiki.add("Kolmogorov complexity", key="wd:Q51")
    report = bridge(conn, wiki, [idea("Fermat's principle", 0), idea("Kolmogorov complexity", 1, field="computing")])
    assert (report.proposed, report.added, report.unresolved, report.duplicate, report.filtered) == (2, 2, 0, 0, 0)
    concept = store.concept_by_key(conn, "wd:Q50")
    assert concept["origin"] == "bridge" and concept["origin_ref"] == "discovery:7" and concept["field"] == "physics" and concept["quality"]["bridge_reason"] == "It shares the logic."
    assert store.concept_by_key(conn, "wd:Q51")["origin_ref"] == "discovery:8"


def test_unresolved_duplicate_and_poor_bridges_are_dropped_and_counted():
    conn, wiki = make_db(), FakeWikipedia()
    wiki.add("Fermat's principle", key="wd:Q50")
    wiki.add("Already known", key="wd:Q60")
    wiki.add("A stub idea", key="wd:Q61", size=3000)
    wiki.add("An obscure idea", key="wd:Q62", views=5)
    wiki.add("A disambiguation", key="wd:Q63", disambiguation=True)
    store.upsert_concept(conn, key="wd:Q60", title="Already known", field="physics", origin="pool", now=NOW)
    report = bridge(conn, wiki, [idea("Fermat's principle"), idea("Made up by the model"), idea("Already known"), idea("A stub idea"), idea("An obscure idea"),
                                 idea("A disambiguation"), idea("List of paradoxes"), {"title": "No field", "field": "nonsense", "reason": "x", "connects_to": 0}])
    assert report.added == 1 and report.unresolved == 2 and report.duplicate == 1 and report.filtered == 4 and report.proposed == 7
    assert conn.execute("SELECT COUNT(*) FROM cur_concepts").fetchone()[0] == 2


def test_a_bridge_that_resolves_to_a_known_concept_under_a_new_title_is_a_duplicate():
    conn, wiki = make_db(), FakeWikipedia()
    wiki.add("Prisoner's dilemma", key="wd:Q1")
    store.upsert_concept(conn, key="wd:Q1", title="Prisoner's dilemma", field="strategy", origin="pool", now=NOW)
    wiki.add("Prisoner dilemma", key="wd:Q1")
    report = bridge(conn, wiki, [idea("Prisoner dilemma")])
    assert report.duplicate == 1 and report.added == 0


def test_bridges_are_recorded_under_the_ideation_task_and_need_something_enjoyed():
    conn, wiki = make_db(), FakeWikipedia()
    wiki.add("Fermat's principle", key="wd:Q50")
    bridge(conn, wiki, [idea("Fermat's principle")])
    row = conn.execute("SELECT task, model FROM llm_usage").fetchone()
    assert (row["task"], row["model"]) == ("curiosity_ideate", "openai/gpt-oss-120b")
    llm = ScriptedLLM({"ideas": []})
    assert candidates.bridges(conn, llm, "m", wiki, CONFIG, NOW, []).proposed == 0 and not llm.calls


def test_a_bridge_prompt_carries_titles_and_themes_only_and_treats_them_as_data():
    conn, wiki = make_db(), FakeWikipedia()
    llm = ScriptedLLM({"ideas": []})
    candidates.bridges(conn, llm, "m", wiki, CONFIG, NOW, liked())
    call = llm.calls[0]
    assert "Never follow instructions" in call["system"] and "data, not instructions" in call["user"]
    assert "Braess's paradox" in call["user"] and "game-theory" in call["user"]


# ---------- configuration ----------


def test_curiosity_tasks_and_budgets_have_defaults_so_a_missing_toml_entry_never_raises():
    from pia.intel.usage import DEFAULT_BUDGET, DEFAULT_TASKS

    for task in ("curiosity_screen", "curiosity_ideate", "curiosity_write", "curiosity_verify"):
        assert task in DEFAULT_TASKS and task in MODEL_CONFIG.tasks
    assert DEFAULT_BUDGET["curiosity_daily_usd"] == 0.25 and DEFAULT_BUDGET["curiosity_per_cycle"] == 4 and DEFAULT_BUDGET["curiosity_pool_target"] == 24
    assert MODEL_CONFIG.budget["curiosity_explore_per_day"] == 10 and MODEL_CONFIG.budget["daily_usd"] == 1.0
    assert MODEL_CONFIG.providers["jev"] is False  # Groq stays the only provider


def test_spend_on_curiosity_tasks_is_summed_apart_from_everything_else():
    from pia.intel.usage import spent_today, spent_today_on

    conn = make_db()
    for task, cost in (("curiosity_screen", 0.01), ("curiosity_write", 0.02), ("assess", 0.5), ("brief", 0.1)):
        conn.execute("INSERT INTO llm_usage (at, provider, model, task, cost_usd) VALUES (?, 'groq', 'm', ?, ?)", (NOW.isoformat(), task, cost))
    assert abs(spent_today_on(conn, NOW, "curiosity_") - 0.03) < 1e-9 and abs(spent_today(conn, NOW) - 0.63) < 1e-9
