"""The worker step, budget gating and Explore next (docs/curiosity/PLAN.md, 8.4, 12, 10.3, 15 M6). A scripted model, a fake Wikipedia."""

import json
import random
import re
from datetime import timedelta

import httpx
import pytest

from pia.curiosity import fields, model, pipeline, screen, sets, store
from pia.intel.usage import Meter, ModelConfig
from pia.llm.client import LLMBadOutput, LLMUnavailable
from pia.store import db
from pia.worker import Services, run_cycle
from tests.curiosity_helpers import NOW, FakeWikipedia, main_snapshot
from tests.platform_helpers import ScriptedLLM, make_db
from tests.test_curiosity_generate import EXTRACT, HTML, braess_wiki, checks, explainer
from tests.test_curiosity_store import concept, discovery_data

CONFIG = fields.load()
MODELS = ModelConfig.load()


def screen_everything(request):
    items = json.loads(re.search(r"<candidates>\n(.*)\n</candidates>", request["user"], re.S).group(1))
    return {"results": [{"index": it["index"], "interest": 0.9, "depth": 0.8, "timeless": True, "suitable": True, "field": it["field"], "fields": [], "angle": "puzzle",
                         "themes": [f"theme-{abs(hash(it['title'])) % 997}", "paradox"], "level": 3} for it in items]}


def model_for_pipeline(extra=None, usage=None):
    def respond(request):
        name = request["schema_name"]
        if extra and name in extra:
            handler = extra[name]
            return handler(request) if callable(handler) else handler
        if name == "concept_screens":
            return screen_everything(request)
        if name == "discovery_explainer":
            return explainer()
        if name == "claim_checks":
            return checks(request)
        if name == "bridge_ideas":
            return {"ideas": []}
        raise AssertionError(f"unexpected model call: {name}")

    llm = ScriptedLLM(respond)
    if usage:
        llm.last_usage = usage
    return llm


def make_services(llm=None, enabled=True, conn=None, budget=None):
    config = ModelConfig.load()
    if budget:
        config.budget.update(budget)
    services = Services(http=httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(404))), config=config,
                        llm=Meter(llm, config, clock=lambda: NOW) if llm is not None else None)
    if conn is not None and enabled:
        store.put_setting(conn, "enabled", True)
        conn.commit()
    return services


def wiki_with(n=14):
    wiki = FakeWikipedia()
    for index in range(n):
        wiki.add(f"Concept {index}", key=f"wd:Q{100 + index}", text=EXTRACT, html=HTML, field=list(CONFIG.fields)[index % len(CONFIG.fields)])
    return wiki


def run_step(conn, services, wiki, now=NOW, **kwargs):
    return pipeline.run(conn, services, services.llm, now, wiki=wiki, rng=random.Random(1), **kwargs)


# ---------- gating ----------


def test_a_disabled_curiosity_does_nothing_at_all():
    conn = make_db()
    llm = model_for_pipeline()
    services = make_services(llm, enabled=False)
    wiki = wiki_with()
    assert run_step(conn, services, wiki) == {"skipped": "Curiosity is switched off"}
    assert not llm.calls and not wiki.calls and conn.execute("SELECT COUNT(*) FROM cur_concepts").fetchone()[0] == 0


def test_without_a_model_the_step_is_skipped_but_the_pool_still_serves_sets():
    conn = make_db()
    store.put_setting(conn, "enabled", True)
    services = make_services(None, conn=conn)
    assert pipeline.run(conn, services, None, NOW, wiki=wiki_with()) == {"skipped": "no model is configured"}


def test_the_global_daily_budget_stops_the_step():
    conn = make_db()
    services = make_services(model_for_pipeline(), conn=conn)
    conn.execute("INSERT INTO llm_usage (at, provider, model, task, cost_usd) VALUES (?, 'groq', 'm', 'assess', 1.0)", (NOW.isoformat(),))
    result = run_step(conn, services, wiki_with())
    assert "daily model budget" in result["skipped"] and not services.llm._llm.calls


def test_curiositys_own_cap_stops_the_step_and_other_spend_does_not_count_against_it():
    conn = make_db()
    services = make_services(model_for_pipeline(), conn=conn)
    conn.execute("INSERT INTO llm_usage (at, provider, model, task, cost_usd) VALUES (?, 'groq', 'm', 'assess', 0.6)", (NOW.isoformat(),))
    conn.commit()
    assert "skipped" not in run_step(conn, services, wiki_with())  # 0.6 of the 1.00 global budget is fine: only curiosity_* counts toward 0.25
    conn.execute("INSERT INTO llm_usage (at, provider, model, task, cost_usd) VALUES (?, 'groq', 'm', 'curiosity_write', 0.25)", (NOW.isoformat(),))
    conn.commit()
    assert "own daily cap" in run_step(conn, services, wiki_with())["skipped"]


def test_yesterdays_spend_does_not_block_today():
    conn = make_db()
    services = make_services(model_for_pipeline(), conn=conn)
    conn.execute("INSERT INTO llm_usage (at, provider, model, task, cost_usd) VALUES (?, 'groq', 'm', 'curiosity_write', 0.9)", ((NOW - timedelta(days=1)).isoformat(),))
    assert "skipped" not in run_step(conn, services, wiki_with())


def test_the_cap_is_re_checked_before_every_write_using_spend_not_yet_flushed():
    conn = make_db()
    llm = model_for_pipeline(usage={"input_tokens": 400_000, "output_tokens": 100_000})  # about $0.12 per write and $0.06 per verification
    services = make_services(llm, conn=conn)
    for n in range(6):
        cid = store.upsert_concept(conn, key=f"wd:Q{n}", title=f"Concept {n}", field="physics", origin="pool", now=NOW, quality={"badge": "good"})[0]
        store.save_screen(conn, cid, {"angle": "puzzle", "themes": [f"t{n}"], "fields": []}, 0.8, True, NOW)
    conn.commit()
    wiki = wiki_with(6)
    result = run_step(conn, services, wiki)
    assert result["written"] == 2 and "own daily cap" in result["stopped"]  # 0.18 then 0.36 exceeds 0.25, so a third is never started
    assert conn.execute("SELECT COUNT(*) FROM cur_discoveries").fetchone()[0] == 2
    assert 0.3 < conn.execute("SELECT SUM(cost_usd) FROM llm_usage WHERE task LIKE 'curiosity_%'").fetchone()[0] < 0.4  # and the spend was flushed to the System page


def test_at_most_curiosity_per_cycle_discoveries_are_written_per_cycle():
    conn = make_db()
    services = make_services(model_for_pipeline(), conn=conn)
    for n in range(9):
        cid = store.upsert_concept(conn, key=f"wd:Q{n}", title=f"Concept {n}", field=list(CONFIG.fields)[n], origin="pool", now=NOW, quality={"badge": "good"})[0]
        store.save_screen(conn, cid, {"angle": "puzzle", "themes": [f"t{n}"], "fields": []}, 0.8, True, NOW)
    conn.commit()
    result = run_step(conn, services, wiki_with(9))
    assert result["written"] == 4 == int(services.config.budget["curiosity_per_cycle"])
    assert store.pool_counts(conn)["screened"] == 5


def test_a_pool_at_its_target_with_nothing_pending_does_nothing():
    conn = make_db()
    for slug in ("mathematics", "software", "ai"):  # an owner with priorities, so Familiar ground and Next door exist from day one
        conn.execute("UPDATE domains SET weight = 1.5 WHERE slug = ?", (slug,))
    for n in range(60):
        slug = list(CONFIG.fields)[n % len(CONFIG.fields)]
        cid = concept(conn, key=f"wd:Q{n + 1}", title=f"Idea {n}", field=slug)
        data = discovery_data(title=f"Idea {n}", field=slug, themes=[f"unique-{n}"], angle=CONFIG.angles[n % 8])
        data["central_idea"] = f"w{n}aa w{n}bb w{n}cc unique"
        store.create_discovery(conn, cid, data, [], NOW)
    services = make_services(model_for_pipeline(), conn=conn)
    result = run_step(conn, services, wiki_with())
    assert result.get("skipped") == "the pool is at its target" and not services.llm._llm.calls


# ---------- a full pass ----------


def test_one_pass_finds_screens_and_writes_and_records_usage_under_curiosity_tasks():
    conn = make_db()
    llm = model_for_pipeline()
    services = make_services(llm, conn=conn)
    wiki = wiki_with(14)
    result = run_step(conn, services, wiki)
    assert result["added"] >= 4 and result["screened"] >= 4 and result["written"] >= 1 and result["ready_after"] == result["written"]
    tasks = {row["task"] for row in conn.execute("SELECT DISTINCT task FROM llm_usage")}
    assert tasks == {"curiosity_screen", "curiosity_write", "curiosity_verify"}
    assert conn.execute("SELECT COUNT(*) FROM cur_discoveries WHERE status = 'ready'").fetchone()[0] == result["written"]
    assert not any(name for name in tasks if not name.startswith("curiosity_"))


def test_repeated_cycles_fill_the_pool_toward_its_target_and_stop():
    conn = make_db()
    services = make_services(model_for_pipeline(), conn=conn, budget={"curiosity_daily_usd": 50.0, "daily_usd": 100.0})
    wiki = wiki_with(240)  # the fake serves each search hit once, and a fill now samples both tiers
    readies = []
    for cycle in range(8):
        result = run_step(conn, services, wiki, now=NOW + timedelta(minutes=10 * cycle))
        readies.append(result.get("ready_after", result["ready"]))
    assert readies == sorted(readies) and readies[-1] >= 16
    assert all(count <= 24 + 8 for count in readies)  # never beyond the target plus one set


def test_a_model_outage_stops_the_step_without_holding_it_against_any_concept():
    conn = make_db()
    services = make_services(ScriptedLLM(LLMUnavailable("down")), conn=conn)
    wiki = wiki_with(12)
    result = run_step(conn, services, wiki)
    assert result["stopped"] == "the model was unavailable" and result["written"] == 0
    assert {c["attempts"] for c in store.concepts(conn, "candidate")} <= {0}


def test_an_outage_while_writing_leaves_the_concept_screened_and_stops():
    conn = make_db()
    llm = model_for_pipeline(extra={"discovery_explainer": lambda request: (_ for _ in ()).throw(LLMUnavailable("429"))})
    services = make_services(llm, conn=conn)
    cid = store.upsert_concept(conn, key="wd:Q1", title="Concept 0", field="physics", origin="pool", now=NOW, quality={"badge": "good"})[0]
    store.save_screen(conn, cid, {"angle": "puzzle", "themes": ["t"], "fields": []}, 0.8, True, NOW)
    conn.commit()
    result = run_step(conn, services, wiki_with(3))
    assert result["stopped"] == "the model was unavailable" and store.get_concept(conn, cid)["status"] == "screened" and store.get_concept(conn, cid)["attempts"] == 0


def test_a_wikipedia_outage_finds_nothing_and_does_not_crash():
    conn = make_db()
    services = make_services(model_for_pipeline(), conn=conn)
    wiki = wiki_with(5)
    wiki.fail.update({"search", "intros", "page_text"})
    result = run_step(conn, services, wiki)
    assert result["added"] == 0 and result["written"] == 0 and result["wikipedia"] == "unavailable"
    assert [c[0] for c in wiki.calls].count("search") == 1  # one failure is enough for the cycle


def test_a_concept_stuck_in_writing_is_recovered_at_the_start_of_a_step():
    conn = make_db()
    services = make_services(model_for_pipeline(), conn=conn)
    cid = store.upsert_concept(conn, key="wd:Q1", title="Concept 0", field="physics", origin="pool", now=NOW, quality={"badge": "good"})[0]
    store.save_screen(conn, cid, {"angle": "puzzle", "themes": ["t"], "fields": []}, 0.8, True, NOW)
    store.set_concept_status(conn, cid, "writing", NOW - timedelta(minutes=45))
    conn.commit()
    result = run_step(conn, services, wiki_with(3))
    assert result["written"] >= 1 and store.get_concept(conn, cid)["status"] == "ready"


def test_the_step_touches_nothing_the_main_feeds_own():
    conn = make_db()
    before = main_snapshot(conn)
    run_step(conn, make_services(model_for_pipeline(), conn=conn), wiki_with(14))
    assert main_snapshot(conn) == before


# ---------- bridges and the choice of field ----------


def test_bridges_are_asked_for_once_per_cycle_and_only_when_something_was_enjoyed():
    conn = make_db()
    llm = model_for_pipeline()
    services = make_services(llm, conn=conn)
    run_step(conn, services, wiki_with(14))
    assert not [c for c in llm.calls if c["schema_name"] == "bridge_ideas"]  # nothing enjoyed yet: no bridge call
    cid = concept(conn, key="wd:Q900", title="Enjoyed idea", field="strategy")
    did = store.create_discovery(conn, cid, discovery_data(title="Enjoyed idea", themes=["game-theory"]), [], NOW)
    store.set_feedback(conn, did, NOW, interest="very")
    conn.commit()
    run_step(conn, services, wiki_with(14), now=NOW + timedelta(minutes=10))
    assert len([c for c in llm.calls if c["schema_name"] == "bridge_ideas"]) == 1


def test_bridge_candidates_enter_the_pool_with_their_origin():
    conn = make_db()
    wiki = wiki_with(6)
    wiki.add("Fermat's principle", key="wd:Q777", text=EXTRACT, html=HTML, field="physics")
    llm = model_for_pipeline(extra={"bridge_ideas": {"ideas": [{"title": "Fermat's principle", "field": "physics", "reason": "A shared logic.", "connects_to": 0}]}})
    services = make_services(llm, conn=conn)
    cid = concept(conn, key="wd:Q900", title="Enjoyed idea", field="strategy")
    did = store.create_discovery(conn, cid, discovery_data(title="Enjoyed idea", themes=["game-theory"]), [], NOW)
    store.set_feedback(conn, did, NOW, interest="very")
    conn.commit()
    result = run_step(conn, services, wiki)
    assert result["bridges"]["added"] == 1
    bridged = store.concept_by_key(conn, "wd:Q777")
    assert bridged["origin"] == "bridge" and bridged["origin_ref"] == f"discovery:{did}"


def profile_with(**kw):
    from tests.test_curiosity_model import inputs

    return model.build_profile(CONFIG, inputs({}, **kw), NOW)


def test_each_order_chooses_a_field_the_way_the_plan_says():
    profile = profile_with(weights={"mathematics": 1.5, "software": 1.5, "ai": 1.5}, prefs={"physics": "muted"})
    rng = random.Random(3)
    for _ in range(20):
        assert pipeline.field_for_order("familiar", profile, CONFIG, {}, rng) in ("mathematics", "computing", "minds-machines")
        adjacent = pipeline.field_for_order("adjacent", profile, CONFIG, {}, rng)
        assert adjacent not in ("mathematics", "computing", "minds-machines", "physics") and adjacent in {"strategy", "philosophy", "linguistics", "engineering", "psychology", "neuroscience"}
        far = pipeline.field_for_order("unexpected", profile, CONFIG, {}, rng)
        assert far not in ("mathematics", "computing", "minds-machines", "physics", "strategy", "philosophy", "linguistics", "engineering", "psychology", "neuroscience")
    exposure = {slug: 5 for slug in CONFIG.fields}
    exposure["exploration"] = 0
    assert pipeline.field_for_order("unexpected", profile, CONFIG, exposure, rng) == "exploration"
    cold = profile_with()
    assert pipeline.field_for_order("familiar", cold, CONFIG, {}, rng) in CONFIG.fields  # no established field: the best-looking one


def test_demand_planning_orders_the_slots_that_would_fall_short():
    conn = make_db()
    orders, ready = pipeline.plan_demand(conn, CONFIG, NOW, 24)
    assert ready == 0 and len(orders) >= 16 and {"familiar", "adjacent", "unexpected"} <= set(orders) and len(orders) == 24


# ---------- the worker cycle ----------


def test_a_cycle_with_curiosity_off_is_exactly_todays_cycle():
    conn = make_db()
    llm = ScriptedLLM(LLMBadOutput("unused"))
    stats = run_cycle(conn, make_services(llm, enabled=False), NOW, fetch=False)
    assert "curiosity" not in stats and not llm.calls
    assert conn.execute("SELECT COUNT(*) FROM cur_concepts").fetchone()[0] == 0 and conn.execute("SELECT COUNT(*) FROM llm_usage").fetchone()[0] == 0


def test_a_cycle_with_curiosity_on_adds_the_step_after_the_core_steps():
    conn = make_db()
    store.put_setting(conn, "enabled", True)
    conn.commit()
    stats = run_cycle(conn, make_services(model_for_pipeline()), NOW, fetch=False)
    assert "curiosity" in stats and list(stats).index("curiosity") > list(stats).index("ranked") and "errors" not in stats


def test_a_curiosity_failure_never_stops_the_rest_of_the_cycle(monkeypatch):
    conn = make_db()
    store.put_setting(conn, "enabled", True)
    conn.commit()

    def boom(*args, **kwargs):
        raise RuntimeError("curiosity exploded")

    monkeypatch.setattr(pipeline, "run", boom)
    stats = run_cycle(conn, make_services(model_for_pipeline()), NOW, fetch=False)
    assert stats["errors"]["curiosity"].startswith("RuntimeError") and "ranked" in stats and "learning_decay" in stats


def test_the_global_budget_skips_curiosity_in_a_cycle_like_every_other_model_step():
    conn = make_db()
    store.put_setting(conn, "enabled", True)
    conn.execute("INSERT INTO llm_usage (at, provider, model, task, cost_usd) VALUES (?, 'groq', 'm', 'assess', 5.0)", (NOW.isoformat(),))
    conn.commit()
    llm = model_for_pipeline()
    stats = run_cycle(conn, make_services(llm), NOW, fetch=False)
    assert "curiosity" not in stats and "budget" in stats and not llm.calls


# ---------- Explore next ----------


def seeded_source(conn):
    cid = concept(conn, key="wd:Q900", title="Braess's paradox", field="strategy")
    data = discovery_data(title="Braess's paradox")
    data["related"] = [{"title": "Nash equilibrium", "why": "the same logic"}, {"title": "Traffic flow", "why": "the setting"}]
    return store.create_discovery(conn, cid, data, [], NOW)


def explore_wiki():
    wiki = braess_wiki()
    wiki.add("Nash equilibrium", key="wd:Q555", text=EXTRACT, html=HTML, field="strategy", aliases=("nash equilibrium",))
    return wiki


def explore(conn, services, wiki, source, title="Nash equilibrium", now=NOW):
    return pipeline.explore(conn, services, services.llm, source, title, now, wiki=wiki)


def test_explore_next_only_accepts_a_title_from_the_discoverys_related_list():
    conn = make_db()
    source = seeded_source(conn)
    services = make_services(model_for_pipeline(), conn=conn)
    with pytest.raises(pipeline.ExploreError) as error:
        explore(conn, services, explore_wiki(), source, title="Some other concept")
    assert error.value.status == 422
    with pytest.raises(pipeline.ExploreError) as error:
        explore(conn, services, explore_wiki(), 9999)
    assert error.value.status == 404


def test_explore_next_makes_the_discovery_and_it_is_never_offered_as_new_again():
    conn = make_db()
    source = seeded_source(conn)
    llm = model_for_pipeline()
    services = make_services(llm, conn=conn)
    result = explore(conn, services, explore_wiki(), source, title="nash EQUILIBRIUM")
    assert result["created"] and store.get_discovery(conn, result["discovery_id"])["status"] == "shown"
    concept_row = store.concept_by_key(conn, "wd:Q555")
    assert concept_row["origin"] == "related" and concept_row["origin_ref"] == f"discovery:{source}" and concept_row["status"] == "used"
    assert {row["task"] for row in conn.execute("SELECT DISTINCT task FROM llm_usage")} == {"curiosity_screen", "curiosity_write", "curiosity_verify"}
    assert [d["id"] for d in store.ready_discoveries(conn)] == [source]  # it is not in the pool either (only the source is)
    again = explore(conn, services, explore_wiki(), source, title="Nash equilibrium")
    assert again == {"discovery_id": result["discovery_id"], "created": False}  # already made: opens at once, at no cost


def test_explore_next_with_no_model_is_a_clear_503_but_an_existing_discovery_still_opens():
    conn = make_db()
    source = seeded_source(conn)
    services = make_services(None)
    with pytest.raises(pipeline.ExploreError) as error:
        pipeline.explore(conn, services, None, source, "Nash equilibrium", NOW, wiki=explore_wiki())
    assert error.value.status == 503 and "GROQ_API_KEY" in str(error.value)
    other = concept(conn, key="wd:Q555", title="Nash equilibrium", field="strategy")
    existing = store.create_discovery(conn, other, discovery_data(title="Nash equilibrium"), [], NOW)
    assert pipeline.explore(conn, services, None, source, "Nash equilibrium", NOW, wiki=explore_wiki())["discovery_id"] == existing


def test_explore_next_is_limited_per_day_and_by_curiosity_cap():
    conn = make_db()
    source = seeded_source(conn)
    services = make_services(model_for_pipeline(), conn=conn, budget={"curiosity_explore_per_day": 1})
    for n in range(1):
        store.upsert_concept(conn, key=f"wd:Q{800 + n}", title=f"Earlier {n}", field="physics", origin="related", now=NOW)
    conn.commit()
    with pytest.raises(pipeline.ExploreError) as error:
        explore(conn, services, explore_wiki(), source)
    assert error.value.status == 429 and "limit" in str(error.value)
    conn2 = make_db()
    source2 = seeded_source(conn2)
    conn2.execute("INSERT INTO llm_usage (at, provider, model, task, cost_usd) VALUES (?, 'groq', 'm', 'curiosity_write', 0.25)", (NOW.isoformat(),))
    with pytest.raises(pipeline.ExploreError) as error:
        explore(conn2, make_services(model_for_pipeline(), conn=conn2), explore_wiki(), source2)
    assert error.value.status == 429 and "cap" in str(error.value)


def test_explore_next_refuses_unsuitable_pages_but_not_merely_unexciting_ones():
    conn = make_db()
    source = seeded_source(conn)
    unsuitable = model_for_pipeline(extra={"concept_screens": lambda request: {"results": [{**screen_everything(request)["results"][0], "suitable": False}]}})
    with pytest.raises(pipeline.ExploreError) as error:
        explore(conn, make_services(unsuitable, conn=conn), explore_wiki(), source)
    assert error.value.status == 422
    conn2 = make_db()
    source2 = seeded_source(conn2)
    dull = model_for_pipeline(extra={"concept_screens": lambda request: {"results": [{**screen_everything(request)["results"][0], "interest": 0.1}]}})
    assert explore(conn2, make_services(dull, conn=conn2), explore_wiki(), source2)["created"]  # the owner asked for it: only unsuitable material is refused


def test_explore_next_maps_outages_and_wikipedia_failures_to_clear_statuses():
    conn = make_db()
    source = seeded_source(conn)
    with pytest.raises(pipeline.ExploreError) as error:
        explore(conn, make_services(ScriptedLLM(LLMUnavailable("down")), conn=conn), explore_wiki(), source)
    assert error.value.status == 503
    wiki = explore_wiki()
    wiki.fail.add("resolve")
    with pytest.raises(pipeline.ExploreError) as error:
        explore(conn, make_services(model_for_pipeline(), conn=conn), wiki, source)
    assert error.value.status == 503


def test_explore_next_refuses_disambiguation_and_excluded_pages():
    conn = make_db()
    source = seeded_source(conn)
    wiki = explore_wiki()
    wiki.entries["Nash equilibrium"]["disambiguation"] = True
    with pytest.raises(pipeline.ExploreError) as error:
        explore(conn, make_services(model_for_pipeline(), conn=conn), wiki, source)
    assert error.value.status == 422


def test_explore_screening_ignores_other_candidates_waiting_in_the_pool():
    conn = make_db()
    source = seeded_source(conn)
    for n in range(30):
        store.upsert_concept(conn, key=f"wd:Q{2000 + n}", title=f"Waiting {n}", field="physics", origin="pool", now=NOW)
    conn.commit()
    llm = model_for_pipeline()
    assert explore(conn, make_services(llm, conn=conn), explore_wiki(), source)["created"]
    screened = [c for c in llm.calls if c["schema_name"] == "concept_screens"]
    assert len(screened) == 1 and len(json.loads(re.search(r"<candidates>\n(.*)\n</candidates>", screened[0]["user"], re.S).group(1))) == 1
    assert store.concept_counts(conn)["candidate"] == 30
