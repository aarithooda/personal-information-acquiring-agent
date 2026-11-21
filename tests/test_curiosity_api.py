"""The Curiosity HTTP API: every endpoint and error path, and the isolation of the main feeds (docs/curiosity/PLAN.md, 11, 14.1, 15 M7)."""

import json
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from pia.curiosity import fields, pipeline, store
from pia.intel.usage import Meter, ModelConfig
from pia.llm.client import LLMUnavailable
from pia.server import auth
from pia.server.app import create_app
from pia.worker import Services
from tests.curiosity_helpers import NOW, FakeWikipedia, main_snapshot
from tests.platform_helpers import ScriptedLLM, add_item, add_source, make_db
from tests.test_curiosity_compose import fill_database
from tests.test_curiosity_generate import EXTRACT, HTML
from tests.test_curiosity_pipeline import model_for_pipeline
from tests.test_curiosity_store import concept, discovery_data

BASE = "http://127.0.0.1"
CONFIG = fields.load()


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now

    def advance(self, **kwargs):
        self.now += timedelta(**kwargs)


@pytest.fixture
def world(tmp_path, monkeypatch):
    path = tmp_path / "platform.db"
    conn = make_db(path)
    services = Services(http=httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(404))), config=ModelConfig())
    clock = Clock()
    app = create_app(path, services, clock=clock)
    wiki = FakeWikipedia()
    monkeypatch.setattr(pipeline, "shared_wikipedia", lambda http: wiki)
    return {"conn": conn, "client": TestClient(app, base_url=BASE), "app": app, "path": path, "services": services, "clock": clock, "wiki": wiki, "tmp": tmp_path}


def with_pool(world, count=40):
    ids = fill_database(world["conn"], count)
    return ids


def enable_generation(world, llm=None):
    """Pretend a model key exists, without ever building the real client: new_meter returns a scripted one."""
    world["services"].groq_key = "test-key-not-real"
    meter_llm = llm or model_for_pipeline()
    world["services"].new_meter = lambda: Meter(meter_llm, world["services"].config, clock=lambda: NOW)
    return meter_llm


# ---------- the current set ----------


def test_an_empty_library_shows_an_honest_empty_state(world):
    body = world["client"].get("/api/curiosity").json()
    assert body["set"] is None and body["pool"] == {"ready": 0, "screened": 0, "writing": 0, "candidates": 0} and body["enabled"] is False
    assert body["can_generate"] is False and body["preparing"] is False and body["sets_left"] == 3 and body["has_earlier"] is False


def test_the_first_visit_composes_the_first_set_and_the_second_returns_the_same_one(world):
    with_pool(world)
    client = world["client"]
    first = client.get("/api/curiosity").json()
    assert first["set"]["size"] == 8 and len(first["set"]["cards"]) == 8 and first["sets_today"] == 1 and first["sets_left"] == 2
    card = first["set"]["cards"][0]
    assert {"id", "title", "hook", "field", "angle", "level", "minutes", "why", "dimension", "saved", "opened", "interest"} <= set(card) and card["why"]
    assert first["set"]["mix"]["unexpected"] >= 2 and first["set"]["partial"] is False
    assert client.get("/api/curiosity").json()["set"]["id"] == first["set"]["id"]


def test_a_new_set_respects_the_daily_allowance_and_never_repeats_a_discovery(world):
    with_pool(world, 60)
    client = world["client"]
    ids = [c["id"] for c in client.get("/api/curiosity").json()["set"]["cards"]]
    for _ in range(2):
        created = client.post("/api/curiosity/sets")
        assert created.status_code == 200 and created.json()["partial"] is False
        ids += [c["id"] for c in created.json()["set"]["cards"]]
    assert len(ids) == len(set(ids)) == 24
    blocked = client.post("/api/curiosity/sets")
    assert blocked.status_code == 409 and "tomorrow" in blocked.json()["detail"]
    world["clock"].advance(days=1)
    assert client.post("/api/curiosity/sets").status_code == 200


def test_a_set_from_a_thin_pool_is_marked_partial_and_an_empty_pool_gives_no_set(world):
    client = world["client"]
    assert client.post("/api/curiosity/sets").json()["set"] is None
    with_pool(world, 4)
    created = client.post("/api/curiosity/sets").json()
    assert created["partial"] is True and len(created["set"]["cards"]) == 4


def test_earlier_sets_are_listed_newest_first_with_paging(world):
    with_pool(world, 60)
    client = world["client"]
    first = client.get("/api/curiosity").json()["set"]["id"]
    second = client.post("/api/curiosity/sets").json()["set"]["id"]
    third = client.post("/api/curiosity/sets").json()["set"]["id"]
    listed = client.get("/api/curiosity/sets").json()["sets"]
    assert [s["id"] for s in listed] == [third, second, first] and client.get("/api/curiosity").json()["has_earlier"] is True
    assert [s["id"] for s in client.get("/api/curiosity/sets", params={"before": third, "limit": 1}).json()["sets"]] == [second]
    assert len(client.get("/api/curiosity/sets", params={"limit": 999}).json()["sets"]) == 3


# ---------- a discovery ----------


def a_discovery(world):
    with_pool(world, 12)
    cards = world["client"].get("/api/curiosity").json()["set"]["cards"]
    return cards[0]["id"]


def test_the_discovery_page_returns_everything_it_needs(world):
    did = a_discovery(world)
    conn = world["conn"]
    body = world["client"].get(f"/api/curiosity/discoveries/{did}").json()
    assert body["id"] == did and body["title"] and body["hook"] and body["central_idea"] and body["sections"][0]["blocks"][0]["status"] == "established"
    assert body["level_name"] in ("Anyone", "General reader", "Curious undergraduate", "Advanced", "Specialist") and body["field_name"] and body["related"][0]["title"] == "Nash equilibrium"
    assert body["related"][0]["discovery_id"] is None and body["image"] is None and body["saved"] is False and body["interest"] is None
    assert body["verification"]["checked"] == 4 and "previous_id" in body and "next_id" in body and body["can_generate"] is False
    assert conn.execute("SELECT COUNT(*) FROM cur_events").fetchone()[0] == 0  # reading the data alone records nothing


def test_viewing_records_the_first_open_and_a_debounced_open_event(world):
    did = a_discovery(world)
    client, conn, clock = world["client"], world["conn"], world["clock"]
    client.get(f"/api/curiosity/discoveries/{did}", params={"view": 1})
    assert store.get_discovery(conn, did)["opened_at"] and len(store.events_for(conn, did, "open")) == 1
    client.get(f"/api/curiosity/discoveries/{did}", params={"view": 1})
    assert len(store.events_for(conn, did, "open")) == 1  # a reload within half an hour is the same visit
    clock.advance(hours=7)
    client.get(f"/api/curiosity/discoveries/{did}", params={"view": 1})
    assert len(store.events_for(conn, did, "open")) == 2  # later: a revisit the model can count


def test_the_previous_and_next_links_walk_the_set(world):
    with_pool(world, 12)
    cards = world["client"].get("/api/curiosity").json()["set"]["cards"]
    first = world["client"].get(f"/api/curiosity/discoveries/{cards[0]['id']}").json()
    middle = world["client"].get(f"/api/curiosity/discoveries/{cards[3]['id']}").json()
    last = world["client"].get(f"/api/curiosity/discoveries/{cards[-1]['id']}").json()
    assert first["previous_id"] is None and first["next_id"] == cards[1]["id"] and middle["previous_id"] == cards[2]["id"] and last["next_id"] is None


def test_unknown_and_withdrawn_discoveries_are_404(world):
    did = a_discovery(world)
    client = world["client"]
    assert client.get("/api/curiosity/discoveries/99999").status_code == 404
    client.post(f"/api/curiosity/discoveries/{did}/report", json={"reason": "inaccurate"})
    assert client.get(f"/api/curiosity/discoveries/{did}").status_code == 404 and client.put(f"/api/curiosity/discoveries/{did}/save").status_code == 404


def test_go_deeper_library_and_related_links_come_from_the_stored_sources(world):
    conn = world["conn"]
    cid = concept(conn, key="wd:Q300", title="Source idea", field="strategy")
    data = discovery_data(title="Source idea")
    data["body"]["deeper"] = ["S2"]
    data["related"] = [{"title": "Known neighbour", "why": "x"}, {"title": "Unknown neighbour", "why": "y"}]
    did = store.create_discovery(conn, cid, data, [
        {"ref": "S1", "role": "grounding", "kind": "encyclopedia", "title": "Source idea", "url": "https://en.wikipedia.org/wiki/Source_idea", "licence": "CC BY-SA 4.0"},
        {"ref": "S2", "role": "deeper", "kind": "paper", "title": "A paper", "doi": "10.1000/x", "url": "https://doi.org/10.1000/x", "year": "1999"},
        {"ref": "L1", "role": "library", "kind": "pia_item", "title": "From the library", "item_id": None}], NOW)
    other = concept(conn, key="wd:Q301", title="Known neighbour", field="physics")
    other_id = store.create_discovery(conn, other, discovery_data(title="Known neighbour"), [], NOW)
    conn.commit()
    body = world["client"].get(f"/api/curiosity/discoveries/{did}").json()
    assert [s["ref"] for s in body["deeper"]] == ["S2"] and body["deeper"][0]["doi"] == "10.1000/x" and [s["ref"] for s in body["library"]] == ["L1"]
    assert body["grounding"]["licence"] == "CC BY-SA 4.0" and {r["title"]: r["discovery_id"] for r in body["related"]} == {"Known neighbour": other_id, "Unknown neighbour": None}


# ---------- events ----------


def test_dwell_and_click_events_are_validated_and_recorded(world):
    did = a_discovery(world)
    client, conn = world["client"], world["conn"]
    url = f"/api/curiosity/discoveries/{did}/events"
    assert client.post(url, json={"kind": "dwell", "value": 61.5, "ref": "sections=4/5"}).json() == {"recorded": True}
    assert client.post(url, json={"kind": "source_click"}).json() == {"recorded": True}
    assert client.post(url, json={"kind": "related_click", "ref": "field:economics"}).json() == {"recorded": True}
    assert [e["kind"] for e in store.events_for(conn, did)] == ["dwell", "source_click", "related_click"]
    assert client.post(url, json={"kind": "dwell", "value": 10}).status_code == 422  # a dwell needs its sections reference
    assert client.post(url, json={"kind": "dwell", "value": 10, "ref": "<script>"}).status_code == 422
    assert client.post(url, json={"kind": "dwell", "value": -5, "ref": "sections=1/5"}).status_code == 422
    assert client.post(url, json={"kind": "dwell", "value": 99999, "ref": "sections=1/5"}).status_code == 422
    assert client.post(url, json={"kind": "applause"}).status_code == 422 and client.post(url, json={"kind": "open"}).status_code == 422 and client.post(url, json={"kind": "save"}).status_code == 422
    assert client.post(url, json={"kind": "related_click", "ref": "field:not-a-field"}).status_code == 422
    assert client.post("/api/curiosity/discoveries/999/events", json={"kind": "source_click"}).status_code == 404


def test_only_the_first_impression_counts_and_events_are_rate_limited(world):
    did = a_discovery(world)
    client = world["client"]
    url = f"/api/curiosity/discoveries/{did}/events"
    assert client.post(url, json={"kind": "impression"}).json() == {"recorded": True} and client.post(url, json={"kind": "impression"}).json() == {"recorded": False}
    codes = [client.post(url, json={"kind": "source_click"}).status_code for _ in range(70)]
    assert codes[:59].count(200) == 59 and codes[-1] == 429
    world["clock"].advance(hours=2)
    assert client.post(url, json={"kind": "source_click"}).status_code == 200


# ---------- feedback, save, report ----------


def test_feedback_replaces_clears_and_validates_and_moves_the_profile(world):
    did = a_discovery(world)
    client = world["client"]
    url = f"/api/curiosity/discoveries/{did}/feedback"
    field = client.get(f"/api/curiosity/discoveries/{did}").json()["field"]

    def mean():
        return next(f for f in client.get("/api/curiosity/profile").json()["fields"] if f["slug"] == field)["mean"]

    before = mean()
    assert client.put(url, json={"interest": "very", "difficulty": "hard"}).json() == {"interest": "very", "difficulty": "hard"}
    assert mean() > before
    assert client.put(url, json={"interest": "not"}).json() == {"interest": "not", "difficulty": "hard"}  # an absent field is left alone
    assert client.put(url, json={"difficulty": None}).json() == {"interest": "not", "difficulty": None}
    assert client.put(url, json={"interest": None}).json() == {"interest": None, "difficulty": None}
    assert mean() == before  # undo is exact
    assert client.put(url, json={"interest": "loved-it"}).status_code == 422 and client.put(url, json={"difficulty": "meh"}).status_code == 422
    assert client.get(f"/api/curiosity/discoveries/{did}").json()["interest"] is None


def test_save_and_unsave_are_idempotent_and_list_in_the_library(world):
    did = a_discovery(world)
    client, conn = world["client"], world["conn"]
    assert client.put(f"/api/curiosity/discoveries/{did}/save").json() == {"saved": True}
    client.put(f"/api/curiosity/discoveries/{did}/save")
    assert [e["kind"] for e in store.events_for(conn, did)] == ["save"]
    assert [c["id"] for c in client.get("/api/curiosity/saved").json()["discoveries"]] == [did]
    assert client.delete(f"/api/curiosity/discoveries/{did}/save").json() == {"saved": False}
    client.delete(f"/api/curiosity/discoveries/{did}/save")
    assert [e["kind"] for e in store.events_for(conn, did)] == ["save", "unsave"] and client.get("/api/curiosity/saved").json()["discoveries"] == []


def test_opened_discoveries_are_listed(world):
    did = a_discovery(world)
    client = world["client"]
    assert client.get("/api/curiosity/opened").json()["discoveries"] == []
    client.get(f"/api/curiosity/discoveries/{did}", params={"view": 1})
    assert [c["id"] for c in client.get("/api/curiosity/opened").json()["discoveries"]] == [did]


def test_reporting_a_problem_withdraws_the_discovery_everywhere(world):
    with_pool(world, 20)
    client, conn = world["client"], world["conn"]
    cards = client.get("/api/curiosity").json()["set"]["cards"]
    did = cards[0]["id"]
    assert client.post(f"/api/curiosity/discoveries/{did}/report", json={"reason": "bad pigeons"}).status_code == 422
    assert client.post(f"/api/curiosity/discoveries/{did}/report", json={"reason": "bad_sources"}).json() == {"withdrawn": True}
    assert store.get_discovery(conn, did)["status"] == "withdrawn" and store.get_discovery(conn, did)["withdrawn_reason"] == "bad_sources"
    assert [e["ref"] for e in store.events_for(conn, did, "report")] == ["bad_sources"]
    assert did not in [c["id"] for c in client.get("/api/curiosity").json()["set"]["cards"]]
    assert did not in [d["id"] for d in store.ready_discoveries(conn)]


# ---------- explore next ----------


def explorable(world):
    conn = world["conn"]
    cid = concept(conn, key="wd:Q900", title="Source idea", field="strategy")
    data = discovery_data(title="Source idea")
    data["related"] = [{"title": "Nash equilibrium", "why": "the same logic"}]
    did = store.create_discovery(conn, cid, data, [], NOW)
    conn.commit()
    world["wiki"].add("Nash equilibrium", key="wd:Q555", text=EXTRACT, html=HTML, field="strategy")
    return did


def test_explore_next_returns_a_new_discovery_then_the_same_one(world):
    did = explorable(world)
    enable_generation(world)
    client = world["client"]
    first = client.post("/api/curiosity/explore", json={"from": did, "title": "Nash equilibrium"})
    assert first.status_code == 200 and first.json()["created"] is True
    target = first.json()["discovery_id"]
    assert [e["ref"] for e in store.events_for(world["conn"], did, "explore_next")] == ["field:strategy"]
    again = client.post("/api/curiosity/explore", json={"from": did, "title": "Nash equilibrium"})
    assert again.json() == {"discovery_id": target, "created": False}
    assert client.get(f"/api/curiosity/discoveries/{did}").json()["related"][0]["discovery_id"] == target


def test_explore_next_refuses_a_title_that_is_not_in_the_related_list(world):
    did = explorable(world)
    enable_generation(world)
    refused = world["client"].post("/api/curiosity/explore", json={"from": did, "title": "Something I typed"})
    assert refused.status_code == 422 and world["conn"].execute("SELECT COUNT(*) FROM cur_concepts WHERE origin = 'related'").fetchone()[0] == 0


def test_explore_next_without_a_key_is_a_clear_503_and_over_the_daily_cap_a_429(world):
    did = explorable(world)
    client = world["client"]
    no_key = client.post("/api/curiosity/explore", json={"from": did, "title": "Nash equilibrium"})
    assert no_key.status_code == 503 and "GROQ_API_KEY" in no_key.json()["detail"]
    enable_generation(world)
    world["services"].config.budget["curiosity_explore_per_day"] = 0
    assert client.post("/api/curiosity/explore", json={"from": did, "title": "Nash equilibrium"}).status_code == 429


def test_explore_next_reports_a_model_outage_and_validates_its_body(world):
    did = explorable(world)
    enable_generation(world, ScriptedLLM(LLMUnavailable("down")))
    client = world["client"]
    assert client.post("/api/curiosity/explore", json={"from": did, "title": "Nash equilibrium"}).status_code == 503
    assert client.post("/api/curiosity/explore", json={"from": did}).status_code == 422 and client.post("/api/curiosity/explore", json={"from": 999, "title": "x"}).status_code == 404


# ---------- images ----------


def test_a_cached_lead_image_is_served_with_its_type_and_nothing_else_is(world):
    did = a_discovery(world)
    conn = world["conn"]
    images = world["tmp"] / "curiosity" / "images"
    images.mkdir(parents=True)
    (images / "c1.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
    (world["tmp"] / "secret.txt").write_text("private")
    conn.execute("UPDATE cur_discoveries SET image = ? WHERE id = ?", (json.dumps({"path": "c1.png", "credit": "A. Person", "licence": "CC BY 4.0", "source_url": "https://commons.wikimedia.org/wiki/File:x.png"}), did))
    conn.commit()
    client = world["client"]
    served = client.get(f"/api/curiosity/images/{did}")
    assert served.status_code == 200 and served.headers["content-type"] == "image/png" and served.content.startswith(b"\x89PNG") and served.headers["x-content-type-options"] == "nosniff"
    detail = client.get(f"/api/curiosity/discoveries/{did}").json()
    assert detail["image"] == {"url": f"/api/curiosity/images/{did}", "credit": "A. Person", "licence": "CC BY 4.0", "source_url": "https://commons.wikimedia.org/wiki/File:x.png"}
    for hostile in ("../../secret.txt", "c1.png/../../secret.txt", "..\\secret.txt", "c1.exe", "/etc/passwd"):
        conn.execute("UPDATE cur_discoveries SET image = ? WHERE id = ?", (json.dumps({"path": hostile, "credit": "", "licence": "", "source_url": ""}), did))
        conn.commit()
        assert client.get(f"/api/curiosity/images/{did}").status_code == 404, hostile
    conn.execute("UPDATE cur_discoveries SET image = NULL WHERE id = ?", (did,))
    conn.commit()
    assert client.get(f"/api/curiosity/images/{did}").status_code == 404


# ---------- the profile and the owner's controls ----------


def test_the_profile_lists_every_field_with_its_state_level_and_settings(world):
    body = world["client"].get("/api/curiosity/profile").json()
    assert len(body["fields"]) == len(CONFIG.fields) and body["settings"] == {"exploration": "balanced", "sets_per_day": 3, "start_level": 3, "enabled": False}
    first = body["fields"][0]
    assert {"slug", "name", "description", "mean", "evidence", "uncertainty", "state", "level", "preference"} <= set(first) and first["level"] == 3 and first["state"] in ("exploring", "established")
    assert body["exploration_options"]["balanced"] == {"familiar": 3, "adjacent": 3, "unexpected": 2} and body["dimension_names"]["unexpected"] == "Far afield" and body["suggestions"] == []


def test_field_preferences_mute_and_unmute(world):
    client = world["client"]
    assert client.put("/api/curiosity/fields/physics", json={"preference": "muted"}).json() == {"slug": "physics", "preference": "muted"}
    physics = next(f for f in client.get("/api/curiosity/profile").json()["fields"] if f["slug"] == "physics")
    assert physics["state"] == "muted" and physics["preference"] == "muted"
    client.put("/api/curiosity/fields/physics", json={"preference": None})
    assert next(f for f in client.get("/api/curiosity/profile").json()["fields"] if f["slug"] == "physics")["preference"] is None
    assert client.put("/api/curiosity/fields/nonsense", json={"preference": "more"}).status_code == 404 and client.put("/api/curiosity/fields/physics", json={"preference": "adore"}).status_code == 422


def test_a_muted_field_never_appears_in_a_new_set(world):
    with_pool(world, 60)
    client = world["client"]
    for slug in list(CONFIG.fields)[:6]:
        client.put(f"/api/curiosity/fields/{slug}", json={"preference": "muted"})
    cards = client.get("/api/curiosity").json()["set"]["cards"]
    assert cards and not {c["field"] for c in cards} & set(list(CONFIG.fields)[:6])


def test_settings_validate_and_update_partially(world):
    client = world["client"]
    assert client.put("/api/curiosity/settings", json={"exploration": "adventurous"}).json()["exploration"] == "adventurous"
    updated = client.put("/api/curiosity/settings", json={"sets_per_day": 5, "start_level": 2}).json()
    assert updated == {"exploration": "adventurous", "sets_per_day": 5, "start_level": 2, "enabled": False}
    for bad in ({"sets_per_day": 6}, {"sets_per_day": 0}, {"start_level": 9}, {"exploration": "reckless"}, {"enabled": "maybe"}):
        assert client.put("/api/curiosity/settings", json=bad).status_code == 422, bad
    assert client.get("/api/bootstrap").json()["curiosity_enabled"] is False
    client.put("/api/curiosity/settings", json={"enabled": True})
    assert client.get("/api/bootstrap").json()["curiosity_enabled"] is True and client.get("/api/curiosity").json()["enabled"] is True


def test_the_exploration_setting_changes_the_next_set(world):
    with_pool(world, 60)
    for slug in ("mathematics", "software", "ai"):  # an owner with priorities, so there is Familiar ground and Next door to compare against
        world["conn"].execute("UPDATE domains SET weight = 1.5 WHERE slug = ?", (slug,))
    world["conn"].commit()
    client = world["client"]
    client.put("/api/curiosity/settings", json={"exploration": "adventurous", "sets_per_day": 5})
    assert client.get("/api/curiosity").json()["set"]["mix"]["unexpected"] == 3


def test_resetting_learning_needs_confirmation_and_keeps_saves_and_history(world):
    did = a_discovery(world)
    client, conn = world["client"], world["conn"]
    client.put(f"/api/curiosity/discoveries/{did}/feedback", json={"interest": "very"})
    client.put(f"/api/curiosity/discoveries/{did}/save")
    client.post(f"/api/curiosity/discoveries/{did}/events", json={"kind": "source_click"})
    assert client.post("/api/curiosity/profile/reset", json={}).status_code == 422 and client.post("/api/curiosity/profile/reset", json={"confirm": False}).status_code == 422
    assert store.get_feedback(conn, did) is not None
    assert client.post("/api/curiosity/profile/reset", json={"confirm": True}).json() == {"reset": True}
    assert store.get_feedback(conn, did) is None and store.events_for(conn, did) == []
    assert [c["id"] for c in client.get("/api/curiosity/saved").json()["discoveries"]] == [did] and client.get("/api/curiosity").json()["set"] is not None


# ---------- search ----------


def test_search_finds_discoveries_by_title_hook_and_theme_and_is_safe(world):
    did = a_discovery(world)
    client = world["client"]
    title = store.get_discovery(world["conn"], did)["title"]
    found = client.get("/api/curiosity/search", params={"q": title, "limit": 20}).json()["results"]
    assert did in [r["id"] for r in found] and found[0]["field_name"]
    assert client.get("/api/curiosity/search", params={"q": "unique-3"}).json()["results"]
    assert client.get("/api/curiosity/search", params={"q": '"; DROP TABLE cur_discoveries; --'}).json() == {"results": []}
    assert client.get("/api/curiosity/search", params={"q": "!!!"}).json() == {"results": []} and client.get("/api/curiosity/search").json() == {"results": []}
    world["conn"].execute("SELECT 1 FROM cur_discoveries LIMIT 1")


# ---------- the system page ----------


def test_the_system_block_reports_the_pool_the_week_and_the_spend(world):
    with_pool(world, 6)
    conn = world["conn"]
    conn.execute("INSERT INTO llm_usage (at, provider, model, task, cost_usd) VALUES (?, 'groq', 'm', 'curiosity_write', 0.0123)", (NOW.isoformat(),))
    conn.execute("INSERT INTO llm_usage (at, provider, model, task, cost_usd) VALUES (?, 'groq', 'm', 'assess', 0.5)", (NOW.isoformat(),))
    cid = concept(conn, key="wd:Q777", title="Failed idea", field="physics")
    store.set_concept_status(conn, cid, "failed", NOW, reason="x", attempt=True)
    conn.commit()
    block = world["client"].get("/api/system").json()["curiosity"]
    assert block["pool"]["ready"] == 6 and block["generated_7d"] == 6 and block["failed_7d"] == 1 and block["spend_today_usd"] == 0.0123 and block["enabled"] is False
    assert {"removed_statements_7d", "withdrawn", "rejected_7d", "sets_today"} <= set(block)


# ---------- the security rules apply to the new routes ----------


def test_every_curiosity_route_needs_a_session_when_a_password_is_set(world):
    did = a_discovery(world)
    client = world["client"]
    auth.set_password(world["conn"], "correct horse battery")
    routes = [("get", "/api/curiosity"), ("post", "/api/curiosity/sets"), ("get", "/api/curiosity/sets"), ("get", f"/api/curiosity/discoveries/{did}"), ("post", f"/api/curiosity/discoveries/{did}/events"),
              ("put", f"/api/curiosity/discoveries/{did}/feedback"), ("put", f"/api/curiosity/discoveries/{did}/save"), ("delete", f"/api/curiosity/discoveries/{did}/save"),
              ("post", f"/api/curiosity/discoveries/{did}/report"), ("post", "/api/curiosity/explore"), ("get", f"/api/curiosity/images/{did}"), ("get", "/api/curiosity/profile"),
              ("put", "/api/curiosity/fields/physics"), ("put", "/api/curiosity/settings"), ("post", "/api/curiosity/profile/reset"), ("get", "/api/curiosity/saved"), ("get", "/api/curiosity/search")]
    for method, path in routes:
        assert getattr(client, method)(path).status_code == 401, (method, path)
    assert client.post("/api/login", json={"password": "correct horse battery"}).status_code == 200
    assert client.get("/api/curiosity").status_code == 200


def test_other_origins_and_unknown_hosts_are_refused_on_curiosity_routes(world):
    did = a_discovery(world)
    client = world["client"]
    evil = {"origin": "https://evil.example"}
    for method, path, body in (("post", "/api/curiosity/sets", None), ("put", f"/api/curiosity/discoveries/{did}/save", None), ("post", f"/api/curiosity/discoveries/{did}/report", {"reason": "inaccurate"}),
                               ("put", "/api/curiosity/settings", {"enabled": True}), ("post", "/api/curiosity/profile/reset", {"confirm": True}), ("post", "/api/curiosity/explore", {"from": did, "title": "x"})):
        response = getattr(client, method)(path, headers=evil, **({"json": body} if body is not None else {}))
        assert response.status_code == 403, path
    assert store.get_discovery(world["conn"], did)["saved_at"] is None and store.get_discovery(world["conn"], did)["status"] != "withdrawn"
    assert client.get("/api/curiosity", headers={"host": "evil.example"}).status_code == 400
    assert client.post("/api/curiosity/sets", headers={"origin": "http://127.0.0.1"}).status_code == 200


# ---------- isolation: the main feeds do not move ----------


def test_a_curiosity_session_leaves_the_main_feeds_byte_identical(world):
    conn, client = world["conn"], world["client"]
    source = add_source(conn, "AI Lab", domains=("ai",))
    for n in range(4):
        add_item(conn, f"Item {n} about agents", source=source, content="A long discussion of design. " * 5)
    conn.execute("UPDATE topics SET level = 2, affinity = 0.3 WHERE id = (SELECT id FROM topics LIMIT 1)")
    conn.commit()
    paths = ["/api/home", "/api/items", "/api/items?view=important", "/api/items?view=latest&state=all", "/api/profile", "/api/bootstrap"]

    def snapshot():
        out = {}
        for path in paths:
            body = client.get(path).content
            if path == "/api/bootstrap":  # the only response that may differ: it now says whether Curiosity is on
                payload = json.loads(body)
                payload.pop("curiosity_enabled")
                body = json.dumps(payload, sort_keys=True).encode()
            out[path] = body
        return out

    with_pool(world, 30)
    enable_generation(world)
    before, rows_before = snapshot(), main_snapshot(conn)
    cards = client.get("/api/curiosity").json()["set"]["cards"]
    for card in cards:
        did = card["id"]
        client.get(f"/api/curiosity/discoveries/{did}", params={"view": 1})
        client.post(f"/api/curiosity/discoveries/{did}/events", json={"kind": "dwell", "value": 300, "ref": "sections=5/5"})
        client.put(f"/api/curiosity/discoveries/{did}/feedback", json={"interest": "very", "difficulty": "easy"})
        client.put(f"/api/curiosity/discoveries/{did}/save")
    client.post(f"/api/curiosity/discoveries/{cards[0]['id']}/report", json={"reason": "confusing"})
    client.put("/api/curiosity/fields/physics", json={"preference": "more"})
    client.put("/api/curiosity/settings", json={"exploration": "adventurous", "enabled": True})
    client.post("/api/curiosity/sets")
    assert snapshot() == before and main_snapshot(conn) == rows_before


# ---------- suggestions to the main profile (9.4) ----------


def liked_in_field(world, field, count, themes=("t",), days_ago=3):
    conn = world["conn"]
    when = NOW - timedelta(days=days_ago)
    for n in range(count):
        cid = concept(conn, key=f"wd:Q{5000 + hash(field) % 500 + n}", title=f"{field} idea {n}", field=field)
        did = store.create_discovery(conn, cid, discovery_data(title=f"{field} idea {n}", field=field, themes=list(themes), angle=CONFIG.angles[n % 8]), [], NOW)
        store.set_feedback(conn, did, when, interest="very")
    conn.commit()


def test_a_raise_space_suggestion_appears_for_an_emerging_linked_field_and_clears_only_through_the_existing_endpoint(world):
    conn, client = world["conn"], world["client"]
    conn.execute("INSERT INTO domains (slug, name, short, weight) VALUES ('economics', 'Economics', 'Economics', 1.0)")
    conn.commit()
    liked_in_field(world, "economics", 3)
    before = main_snapshot(conn)
    suggestions = client.get("/api/curiosity/profile").json()["suggestions"]
    assert [s["kind"] for s in suggestions] == ["raise_space"] and suggestions[0]["domain"] == "economics" and "Raise Economics to Priority" in suggestions[0]["text"] and suggestions[0]["count"] == 3
    assert main_snapshot(conn) == before and conn.execute("SELECT weight FROM domains WHERE slug = 'economics'").fetchone()[0] == 1.0  # nothing moved on its own
    assert client.put("/api/domains/economics", json={"weight": 1.5}).status_code == 200  # the owner's click: the existing function
    assert client.get("/api/curiosity/profile").json()["suggestions"] == []


def test_a_theme_enjoyed_four_times_that_matches_a_topic_suggests_following_it(world):
    conn, client = world["conn"], world["client"]
    conn.execute("INSERT INTO topics (slug, name, kind, created_at) VALUES ('game-theory', 'Game theory', 'topic', ?)", (NOW.isoformat(),))
    conn.commit()
    liked_in_field(world, "strategy", 3, themes=("game-theory",))
    assert [s for s in client.get("/api/curiosity/profile").json()["suggestions"] if s["kind"] == "follow_topic"] == []  # three is not enough
    liked_in_field(world, "mathematics", 1, themes=("game-theory",))
    follow = [s for s in client.get("/api/curiosity/profile").json()["suggestions"] if s["kind"] == "follow_topic"]
    assert len(follow) == 1 and follow[0]["topic_name"] == "Game theory" and follow[0]["count"] == 4
    topic_id = follow[0]["topic_id"]
    assert conn.execute("SELECT level FROM topics WHERE id = ?", (topic_id,)).fetchone()[0] is None
    assert client.put(f"/api/topics/{topic_id}", json={"level": 2}).status_code == 200
    assert [s for s in client.get("/api/curiosity/profile").json()["suggestions"] if s["kind"] == "follow_topic"] == []


def test_no_suggestion_for_a_space_that_is_already_a_priority(world):
    conn, client = world["conn"], world["client"]
    conn.execute("INSERT INTO domains (slug, name, short, weight) VALUES ('economics', 'Economics', 'Economics', 1.5)")
    conn.commit()
    liked_in_field(world, "economics", 3)
    assert client.get("/api/curiosity/profile").json()["suggestions"] == []
