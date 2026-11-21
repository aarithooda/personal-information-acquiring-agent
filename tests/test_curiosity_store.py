"""Migration 3 and the Curiosity store (docs/curiosity/PLAN.md, sections 6 and 15 M1)."""

import json
import sqlite3
from datetime import timedelta

import pytest

from pia.curiosity import store
from pia.store import db
from pia.store.schema import MIGRATIONS
from tests.platform_helpers import NOW, make_db

CUR_TABLES = {"cur_concepts", "cur_discoveries", "cur_sources", "cur_texts", "cur_sets", "cur_set_items", "cur_feedback", "cur_events",
              "cur_field_prefs", "cur_fts"}


def tables(conn) -> set[str]:
    return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")}


def discovery_data(title="Braess's paradox", **overrides) -> dict:
    data = {"title": title, "hook": "Adding a road can make everyone slower.", "central_idea": "Selfish routing can beat the best network.",
            "body": {"sections": [{"heading": "Idea", "blocks": [{"type": "paragraph", "text": "A road is added.", "status": "established", "refs": ["S1"]}]}],
                     "open_questions": []},
            "field": "strategy", "fields": ["mathematics"], "angle": "puzzle", "themes": ["game-theory", "traffic"], "level": 3, "minutes": 6,
            "related": [{"title": "Nash equilibrium", "why": "the same logic"}], "verify": {"checked": 4, "dropped": 0}, "model": "fake", "version": "write-v1"}
    data.update(overrides)
    return data


def concept(conn, key="wd:Q1", title="Braess's paradox", field="strategy"):
    return store.upsert_concept(conn, key=key, title=title, field=field, origin="pool", now=NOW, pageid=1)[0]


def test_migration_three_creates_the_curiosity_tables_and_touches_nothing_else():
    assert len(MIGRATIONS) == 3
    conn = make_db()
    assert db.schema_version(conn) == 3
    assert CUR_TABLES <= tables(conn)
    old = sqlite3.connect(":memory:")
    old.row_factory = sqlite3.Row
    for version, script in enumerate(MIGRATIONS[:2], start=1):
        old.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {version};\nCOMMIT;")
    before = {row["name"]: row["sql"] for row in old.execute("SELECT name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}
    old.executescript(f"BEGIN;\n{MIGRATIONS[2]}\nPRAGMA user_version = 3;\nCOMMIT;")
    after = {row["name"]: row["sql"] for row in old.execute("SELECT name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}
    changed = {name for name in before if after.get(name) != before[name]}
    assert not changed, f"migration 3 altered existing objects: {changed}"
    assert all(name.startswith(("cur_", "idx_cur_", "sqlite_")) for name in set(after) - set(before))


def test_a_version_two_database_upgrades_to_three_with_its_data_intact(tmp_path):
    path = tmp_path / "v2.db"
    old = sqlite3.connect(path)
    for version, script in enumerate(MIGRATIONS[:2], start=1):
        old.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {version};\nCOMMIT;")
    old.execute("INSERT INTO settings (key, value) VALUES ('keep', '1')")
    old.commit()
    old.close()
    upgraded = db.connect(path)
    assert db.schema_version(upgraded) == 3
    assert db.get_setting(upgraded, "keep") == 1
    assert CUR_TABLES <= tables(upgraded)


def test_the_concept_key_is_the_identity_and_a_concept_is_never_added_twice():
    conn = make_db()
    first, created = store.upsert_concept(conn, key="wd:Q42", title="Douglas Adams", field="art-literature", origin="pool", now=NOW)
    again, created_again = store.upsert_concept(conn, key="wd:Q42", title="A different title for the same idea", field="philosophy", origin="bridge", now=NOW)
    assert created and not created_again and first == again
    assert store.get_concept(conn, first)["title"] == "Douglas Adams"
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO cur_concepts (key, title, field, origin, created_at, updated_at) VALUES ('wd:Q42', 'x', 'f', 'pool', 'a', 'b')")


def test_concept_status_is_constrained():
    conn = make_db()
    cid = concept(conn)
    with pytest.raises(ValueError):
        store.set_concept_status(conn, cid, "bogus", NOW)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE cur_concepts SET status = 'bogus' WHERE id = ?", (cid,))


def test_a_discovery_round_trips_with_sources_and_marks_its_concept_ready():
    conn = make_db()
    cid = concept(conn)
    sources = [{"ref": "S1", "role": "grounding", "kind": "encyclopedia", "title": "Braess's paradox", "url": "https://en.wikipedia.org/wiki/Braess%27s_paradox",
                "publisher": "Wikipedia", "licence": "CC BY-SA 4.0"},
               {"ref": "S2", "role": "deeper", "kind": "paper", "title": "Über ein Paradoxon", "doi": "10.1007/bf01918335", "year": "1968"}]
    did = store.create_discovery(conn, cid, discovery_data(), sources, NOW)
    conn.commit()
    found = store.get_discovery(conn, did)
    assert found["body"]["sections"][0]["blocks"][0]["refs"] == ["S1"]
    assert found["themes"] == ["game-theory", "traffic"] and found["fields"] == ["mathematics"] and found["status"] == "ready"
    assert [s["ref"] for s in store.discovery_sources(conn, did)] == ["S1", "S2"]
    assert store.get_concept(conn, cid)["status"] == "ready"
    assert store.discovery_for_concept(conn, cid)["id"] == did
    with pytest.raises(sqlite3.IntegrityError):  # one discovery per concept
        store.create_discovery(conn, cid, discovery_data(), [], NOW)


def test_the_full_text_index_follows_the_discovery_and_is_searchable_by_theme():
    conn = make_db()
    did = store.create_discovery(conn, concept(conn), discovery_data(), [], NOW)
    assert [row["id"] for row in store.search_discoveries(conn, "paradox")] == [did]
    assert [row["id"] for row in store.search_discoveries(conn, "traffic")] == [did]
    assert [row["id"] for row in store.search_discoveries(conn, "game")] == [did]  # the theme slug 'game-theory' is indexed as words
    conn.execute("UPDATE cur_discoveries SET title = 'Renamed idea' WHERE id = ?", (did,))
    assert store.search_discoveries(conn, "paradox") == []  # the old title is gone from the index
    assert [row["id"] for row in store.search_discoveries(conn, "renamed")] == [did]
    conn.execute("DELETE FROM cur_discoveries WHERE id = ?", (did,))
    assert store.search_discoveries(conn, "renamed") == []


def test_withdrawn_discoveries_are_not_searchable():
    conn = make_db()
    did = store.create_discovery(conn, concept(conn), discovery_data(), [], NOW)
    store.withdraw(conn, did, "inaccurate")
    assert store.search_discoveries(conn, "paradox") == []


def test_a_set_marks_discoveries_shown_and_concepts_used_and_keeps_order():
    conn = make_db()
    ids = [store.create_discovery(conn, concept(conn, key=f"wd:Q{n}", title=f"Idea {n}"), discovery_data(title=f"Idea {n}"), [], NOW) for n in range(3)]
    assert len(store.ready_discoveries(conn)) == 3
    set_id = store.create_set(conn, "balanced", {"mix": {"familiar": 2}}, False,
                              [{"discovery_id": ids[2], "dimension": "familiar", "why": "In your field"},
                               {"discovery_id": ids[0], "dimension": "unexpected", "why": "Far afield: something new"}], NOW)
    got = store.get_set(conn, set_id)
    assert [item["discovery_id"] for item in got["items"]] == [ids[2], ids[0]]
    assert got["plan"] == {"mix": {"familiar": 2}} and got["partial"] == 0
    assert {d["id"] for d in store.ready_discoveries(conn)} == {ids[1]}
    assert store.get_discovery(conn, ids[0])["status"] == "shown" and store.get_discovery(conn, ids[0])["shown_at"]
    assert store.get_concept(conn, store.get_discovery(conn, ids[0])["concept_id"])["status"] == "used"
    assert store.latest_set(conn)["id"] == set_id
    assert [s["id"] for s in store.sets_before(conn, None)] == [set_id]
    assert store.sets_created_since(conn, NOW - timedelta(hours=1)) == 1 and store.sets_created_since(conn, NOW + timedelta(hours=1)) == 0


def test_feedback_replaces_and_clearing_both_fields_deletes_the_row():
    conn = make_db()
    did = store.create_discovery(conn, concept(conn), discovery_data(), [], NOW)
    assert store.set_feedback(conn, did, NOW, interest="very")["interest"] == "very"
    assert store.set_feedback(conn, did, NOW + timedelta(days=200), difficulty="hard")["difficulty"] == "hard"
    kept = store.get_feedback(conn, did)
    assert kept["interest"] == "very" and kept["updated_at"].startswith("2026-11-15") and kept["difficulty_at"].startswith("2027-")  # answering one question never re-dates the other
    store.set_feedback(conn, did, NOW, interest="not")
    assert store.get_feedback(conn, did)["interest"] == "not"
    store.set_feedback(conn, did, NOW, clear_interest=True)
    assert store.get_feedback(conn, did)["interest"] is None and store.get_feedback(conn, did)["difficulty"] == "hard"
    assert store.set_feedback(conn, did, NOW, clear_difficulty=True) is None
    assert store.get_feedback(conn, did) is None
    with pytest.raises(sqlite3.IntegrityError):
        store.set_feedback(conn, did, NOW, interest="loved-it")


def test_events_are_validated_and_cascade_with_their_discovery():
    conn = make_db()
    did = store.create_discovery(conn, concept(conn), discovery_data(), [], NOW)
    store.add_event(conn, did, "dwell", NOW, value=61.5, ref="sections=4/5")
    assert store.events_for(conn, did, "dwell")[0]["value"] == 61.5
    with pytest.raises(sqlite3.IntegrityError):
        store.add_event(conn, did, "applause", NOW)
    conn.execute("DELETE FROM cur_discoveries WHERE id = ?", (did,))
    assert store.events_since(conn) == []


def test_a_concept_stuck_in_writing_is_recovered_after_thirty_minutes_only():
    conn = make_db()
    cid = concept(conn)
    store.set_concept_status(conn, cid, "writing", NOW)
    assert store.recover_stuck(conn, NOW + timedelta(minutes=29)) == 0
    assert store.recover_stuck(conn, NOW + timedelta(minutes=31)) == 1
    assert store.get_concept(conn, cid)["status"] == "screened"


def test_field_preferences_set_and_clear():
    conn = make_db()
    store.set_field_pref(conn, "physics", "more", NOW)
    store.set_field_pref(conn, "physics", "muted", NOW)
    assert store.field_prefs(conn) == {"physics": "muted"}
    store.set_field_pref(conn, "physics", None, NOW)
    assert store.field_prefs(conn) == {}
    with pytest.raises(sqlite3.IntegrityError):
        store.set_field_pref(conn, "physics", "adore", NOW)


def test_settings_default_and_persist():
    conn = make_db()
    assert store.get_settings(conn) == {"exploration": "balanced", "sets_per_day": 3, "start_level": 3, "enabled": False}
    store.put_setting(conn, "sets_per_day", 5)
    assert store.get_settings(conn)["sets_per_day"] == 5
    with pytest.raises(ValueError):
        store.put_setting(conn, "nonsense", 1)


def test_the_text_cache_round_trips():
    conn = make_db()
    store.put_text(conn, "https://en.wikipedia.org/wiki/X", NOW, ok=True, text="body", citations=[{"title": "T"}], links=["Y"], revision="123")
    got = store.get_text(conn, "https://en.wikipedia.org/wiki/X")
    assert got["ok"] == 1 and got["citations"] == [{"title": "T"}] and got["links"] == ["Y"] and got["revision"] == "123"


def test_ready_discoveries_carry_the_concept_score_and_key():
    conn = make_db()
    cid = concept(conn)
    conn.execute("UPDATE cur_concepts SET score = 0.8 WHERE id = ?", (cid,))
    store.create_discovery(conn, cid, discovery_data(), [], NOW)
    pool = store.ready_discoveries(conn)
    assert pool[0]["score"] == 0.8 and pool[0]["concept_key"] == "wd:Q1"
    json.dumps(pool[0])
