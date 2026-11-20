"""Discussions, the parts below HTTP: the migration, the store, citations, the anchor, context building and one turn."""

import hashlib
import json
import sqlite3
from datetime import timedelta

import pytest

from pia.discuss import citations, context, store, turn
from pia.discuss.anchor import Anchor
from pia.discuss.prompts import DISCUSS_VERSION
from pia.intel import learn
from pia.intel.usage import Meter, ModelConfig, estimate_tokens
from pia.llm.client import LLMRateLimited, LLMTooLarge, LLMUnavailable
from pia.store import db
from pia.store.schema import MIGRATIONS
from tests.platform_helpers import NOW, Break, ScriptedChat, Wait, add_item, add_source, make_db, topic_id

CONFIG = ModelConfig(prices={"openai/gpt-oss-120b": {"provider": "groq", "input": 0.15, "output": 0.60}})
DISCUSS = CONFIG.discuss


@pytest.fixture
def conn():
    connection = make_db()
    add_source(connection, "AI Lab", domains=("ai",))
    return connection


def new_item(conn, title="Black holes are not quite black", content="Hawking radiation is thermal emission from black holes. " * 40):
    return add_item(conn, title, content=content)


def begin(conn, item_id=None, *, now=NOW):
    item_id = item_id or new_item(conn)
    return store.create(conn, Anchor.from_item(conn, item_id), now)


def run(conn, chat, discussion_id, text="Why is that?", *, config=CONFIG, cancelled=lambda: False, now=NOW):
    """Save an owner message and run one turn, as the API does. Returns (events, owner message id)."""
    events: list[tuple[str, dict]] = []
    discussion = store.get(conn, discussion_id)
    owner = turn.save_owner_message(conn, discussion, text, "text", now)
    turn.run_turn(conn, Meter(chat, config), config, discussion_id, owner["id"], now=lambda: now, emit=lambda e, d: events.append((e, d)), cancelled=cancelled)
    return events, owner["id"]


def names(events):
    return [name for name, _ in events]


# ---------- the migration ----------


def test_the_migration_adds_every_discussions_table_and_the_usage_columns():
    fresh = db.connect(":memory:")
    tables = {row[0] for row in fresh.execute("SELECT name FROM sqlite_master WHERE type IN ('table')")}
    assert {"discussions", "discussion_messages", "discussion_sources", "message_citations", "learning_records", "concepts", "concept_events",
            "learning_item_events", "discussions_fts"} <= tables
    columns = {row["name"]: row for row in fresh.execute("PRAGMA table_info(llm_usage)")}
    assert columns["unit"]["dflt_value"] == "'tokens'" and columns["quantity"]["dflt_value"] == "0"
    assert db.schema_version(fresh) == len(MIGRATIONS) == 4


def test_the_migration_is_append_only_and_upgrades_a_database_with_data():
    assert [hashlib.sha256(script.encode()).hexdigest()[:16] for script in MIGRATIONS[:2]] == ["38d88f95a1862106", "1c779a69f1b914b3"]  # released: never edited
    old = sqlite3.connect(":memory:")
    old.row_factory = sqlite3.Row
    old.execute("PRAGMA foreign_keys = ON")
    for version, script in enumerate(MIGRATIONS[:2], start=1):
        old.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {version};\nCOMMIT;")
    old.execute("INSERT INTO llm_usage (at, provider, model, task, cost_usd) VALUES ('2026-11-01', 'groq', 'm', 'brief', 0.5)")
    old.commit()
    db._migrate(old)
    assert db.schema_version(old) == 4
    row = old.execute("SELECT cost_usd, unit, quantity FROM llm_usage").fetchone()
    assert tuple(row) == (0.5, "tokens", 0.0)


# ---------- the store ----------


def test_creating_a_discussion_snapshots_the_anchor_and_leaves_the_items_read_state_alone(conn):
    unread = new_item(conn)
    read = new_item(conn, "A proof about primes")
    conn.execute("UPDATE items SET read_at = ?, opened_at = ? WHERE id = ?", (db.iso(NOW), db.iso(NOW), read))
    conn.commit()
    before = [tuple(conn.execute("SELECT read_at, opened_at FROM items WHERE id = ?", (i,)).fetchone()) for i in (unread, read)]
    first, second = begin(conn, unread), begin(conn, read)
    assert [tuple(conn.execute("SELECT read_at, opened_at FROM items WHERE id = ?", (i,)).fetchone()) for i in (unread, read)] == before
    assert conn.execute("SELECT COUNT(*) FROM learning_item_events").fetchone()[0] == 0  # not even `discussed`: no message yet
    shape = store.detail_of(conn, first)
    assert shape["title"] == "Black holes are not quite black" and shape["messages"] == [] and shape["anchor"]["kind"] == "article" and shape["status"] == "active"
    assert shape["suggested"] and second != first


def test_each_discussion_records_one_discuss_signal_and_deleting_it_keeps_the_feed_effect(conn):
    item = new_item(conn)
    conn.execute("INSERT INTO item_topics (item_id, topic_id, weight) VALUES (?, ?, 1.0)", (item, topic_id(conn, "Large language models")))
    conn.commit()
    affinity = lambda: conn.execute("SELECT affinity FROM topics WHERE id = ?", (topic_id(conn, "Large language models"),)).fetchone()[0]  # noqa: E731
    discussion = begin(conn, item)
    assert affinity() == pytest.approx(learn.SIGNALS["discuss"]) and learn.SIGNALS["discuss"] == 0.22
    events = conn.execute("SELECT kind, ref FROM events WHERE kind = 'discuss'").fetchall()
    assert [tuple(e) for e in events] == [("discuss", f"discussion:{discussion}")]
    store.add_message(conn, discussion, "owner", "hello", NOW)
    store.add_message(conn, discussion, "assistant", "hi", NOW)  # messages teach the feed nothing more
    assert affinity() == pytest.approx(0.22)
    store.delete_discussion(conn, discussion)
    assert affinity() == pytest.approx(0.22) and conn.execute("SELECT COUNT(*) FROM events WHERE kind = 'discuss'").fetchone()[0] == 1


def test_there_is_no_discussion_without_an_anchor(conn):
    with pytest.raises(ValueError):
        store.create(conn, Anchor(title="  "), NOW)
    assert Anchor.from_item(conn, 999) is None


def test_messages_keep_the_count_the_activity_time_and_the_search_index(conn):
    discussion = begin(conn)
    later = NOW + timedelta(hours=1)
    store.add_message(conn, discussion, "owner", "What is the information paradox?", NOW)
    store.add_message(conn, discussion, "assistant", "It concerns whether evaporation destroys information.", later)
    row = store.get(conn, discussion)
    assert row["message_count"] == 2 and row["last_message_at"] == db.iso(later)
    hits = lambda q: [r[0] for r in conn.execute("SELECT rowid FROM discussions_fts WHERE discussions_fts MATCH ?", (q,))]  # noqa: E731
    assert hits('"paradox"') == [discussion] and hits('"evaporation"') == [discussion] and hits('"quite"') == [discussion]  # title words too
    store.rename(conn, discussion, "My own title")
    assert store.get(conn, discussion)["title_source"] == "owner" and hits('"owner"') == [] and hits('"title"') == [discussion]
    with pytest.raises(ValueError):
        store.rename(conn, discussion, "   ")


def test_a_failed_reply_is_hidden_once_a_later_reply_succeeds(conn):
    discussion = begin(conn)
    store.add_message(conn, discussion, "owner", "q", NOW)
    failed = store.add_message(conn, discussion, "assistant", "half", NOW, status="failed", error="broke")
    assert [m["id"] for m in store.visible_messages(conn, discussion)][-1] == failed and store.get(conn, discussion)["message_count"] == 2
    assert store.retryable_owner_message(conn, discussion)["content"] == "q"
    store.add_message(conn, discussion, "assistant", "whole", NOW)
    assert [m["content"] for m in store.visible_messages(conn, discussion)] == ["q", "whole"] and store.get(conn, discussion)["message_count"] == 2
    assert store.retryable_owner_message(conn, discussion) is None  # a finished reply is never retried
    assert conn.execute("SELECT COUNT(*) FROM discussion_messages WHERE status = 'failed'").fetchone()[0] == 1  # kept for the record


def test_the_discussed_fact_needs_a_message_is_written_once_and_is_never_a_read(conn):
    item = new_item(conn)
    discussion = begin(conn, item)
    assert store.record_discussed(conn, discussion, None, NOW) is False
    assert store.record_discussed(conn, discussion, item, NOW) is True and store.record_discussed(conn, discussion, item, NOW) is False
    assert [tuple(r) for r in conn.execute("SELECT kind, discussion_id FROM learning_item_events")] == [("discussed", discussion)]
    db.set_setting(conn, "learning_paused", True)
    assert store.record_discussed(conn, begin(conn, item), item, NOW) is False  # paused learning notes nothing


def build_evidence(conn):
    """A discussion with learning evidence of every kind, next to evidence that did not come from it."""
    item = new_item(conn)
    discussion = begin(conn, item)
    other = begin(conn, new_item(conn, "Another article"))
    message = store.add_message(conn, discussion, "owner", "T is proportional to 1/M", NOW)
    ids = {}
    for slug in ("hawking-radiation", "temperature", "entropy", "kept-by-override", "elsewhere", "hidden-one"):
        ids[slug] = conn.execute("INSERT INTO concepts (slug, name, created_at) VALUES (?, ?, ?)", (slug, slug, db.iso(NOW))).lastrowid
    conn.execute("UPDATE concepts SET override = 'understood' WHERE slug = 'kept-by-override'")
    conn.execute("UPDATE concepts SET hidden = 1 WHERE slug = 'hidden-one'")

    def event(concept, kind, discussion_id=discussion, **extra):
        conn.execute("INSERT INTO concept_events (concept_id, kind, discussion_id, message_id, other_concept, note, created_at) VALUES (?, ?, ?, ?, ?, 'n', ?)",
                     (ids[concept], kind, discussion_id, message if discussion_id == discussion else None, extra.get("other"), db.iso(NOW)))

    event("hawking-radiation", "understood"); event("hawking-radiation", "discussed")
    event("temperature", "discussed"); event("temperature", "asked"); event("temperature", "misconception")
    event("entropy", "discussed"); event("entropy", "connected", other=ids["temperature"])
    event("kept-by-override", "discussed"); event("hidden-one", "asked")
    event("hawking-radiation", "encountered", None)  # evidence from reading, not from the discussion
    event("elsewhere", "discussed", other)  # evidence from another discussion
    conn.execute("INSERT INTO learning_item_events (item_id, kind, seconds, created_at) VALUES (?, 'read', 120, ?)", (item, db.iso(NOW)))
    store.record_discussed(conn, discussion, item, NOW)
    conn.execute("INSERT INTO discussion_sources (discussion_id, ordinal, kind, url, title, created_at) VALUES (?, 1, 'web', 'https://e.org/a', 'A', ?)", (discussion, db.iso(NOW)))
    conn.execute("INSERT INTO learning_records (discussion_id, content, upto_message, model, version, created_at) VALUES (?, '{}', ?, 'm', 'v', ?)", (discussion, message, db.iso(NOW)))
    conn.commit()
    return discussion, other, item, ids


def test_deletion_impact_counts_exactly_what_the_cascade_removes(conn):
    discussion, _, item, _ = build_evidence(conn)
    impact = store.deletion_impact(conn, discussion)
    assert impact == {"messages": 1, "sources": 1, "has_record": True, "understood": 1, "discussed": 4, "asked": 2, "misconceptions": 1, "explored": 5, "connections": 1,
                      "items_discussed": [{"id": item, "title": "Black holes are not quite black"}]}
    assert store.deletion_impact(conn, 9999) is None
    conn.execute("UPDATE concept_events SET removed_at = ? WHERE kind = 'understood'", (db.iso(NOW),))  # the owner already removed that evidence
    assert store.deletion_impact(conn, discussion)["understood"] == 0


def test_deleting_removes_derived_evidence_and_keeps_everything_else(conn):
    discussion, other, item, ids = build_evidence(conn)
    assert store.delete_discussion(conn, discussion) is True
    count = lambda sql, *a: conn.execute(sql, a).fetchone()[0]  # noqa: E731
    assert count("SELECT COUNT(*) FROM discussions WHERE id = ?", discussion) == 0
    for table in ("discussion_messages", "discussion_sources", "learning_records"):
        assert count(f"SELECT COUNT(*) FROM {table} WHERE discussion_id = ?", discussion) == 0
    assert count("SELECT COUNT(*) FROM concept_events WHERE discussion_id = ?", discussion) == 0
    assert count("SELECT COUNT(*) FROM learning_item_events WHERE kind = 'discussed'") == 0
    assert count("SELECT COUNT(*) FROM discussions_fts WHERE rowid = ?", discussion) == 0
    # kept: reader-time evidence, the other discussion and its concept, the encountered event, the owner's override and hidden choice
    assert count("SELECT COUNT(*) FROM learning_item_events WHERE kind = 'read' AND item_id = ?", item) == 1
    assert count("SELECT COUNT(*) FROM discussions WHERE id = ?", other) == 1
    surviving = {row[0] for row in conn.execute("SELECT slug FROM concepts")}
    assert surviving == {"hawking-radiation", "elsewhere", "kept-by-override", "hidden-one"}  # temperature and entropy had nothing left
    assert [r[0] for r in conn.execute("SELECT kind FROM concept_events WHERE concept_id = ?", (ids["hawking-radiation"],))] == ["encountered"]
    assert store.delete_discussion(conn, discussion) is False


def test_a_concept_another_concept_connects_to_is_not_deleted_from_under_it(conn):
    discussion, other, _, ids = build_evidence(conn)
    conn.execute("INSERT INTO concept_events (concept_id, kind, discussion_id, other_concept, note, created_at) VALUES (?, 'connected', ?, ?, 'n', ?)",
                 (ids["elsewhere"], other, ids["entropy"], db.iso(NOW)))
    store.delete_discussion(conn, discussion)
    assert "entropy" in {row[0] for row in conn.execute("SELECT slug FROM concepts")}


def test_a_discussion_survives_deleting_its_item(conn):
    item = new_item(conn)
    discussion = begin(conn, item)
    store.add_message(conn, discussion, "owner", "hi", NOW)
    conn.execute("DELETE FROM items WHERE id = ?", (item,))
    conn.commit()
    shape = store.detail_of(conn, discussion)
    assert shape["item_id"] is None and shape["anchor"]["item_available"] is False and shape["title"] == "Black holes are not quite black" and len(shape["messages"]) == 1
    assert [m["role"] for m in context.build(conn, store.get(conn, discussion), store.messages(conn, discussion)[0], DISCUSS).messages] == ["system", "system", "user"]  # the second is the length reminder


# ---------- citations ----------


@pytest.mark.parametrize("text, allowed, expected, cited, removed", [
    ("Hot [1] and fast.", set(), "Hot and fast.", [], 1),  # milestone 1: no sources, every marker goes
    ("Hot [1] and fast [2].", {1, 2}, "Hot [1] and fast [2].", [1, 2], 0),
    ("Claim [3].", {1}, "Claim.", [], 1),  # out of range
    ("Claim [1][1] again [1].", {1}, "Claim [1][1] again [1].", [1], 0),  # repeated markers are fine and counted once
    ("Both [1, 4].", {1}, "Both [1].", [1], 1),  # a list keeps the allowed numbers
    ("Both [2,3].", {1}, "Both.", [], 2),
    ("See [the paper](https://e.org) [1].", {1}, "See [the paper](https://e.org) [1].", [1], 0),  # links are not citations
    ("Use `a[1]` in code [1].", set(), "Use `a[1]` in code.", [], 1),  # code spans are left alone
    ("A pair [0, 5] or [n] is prose [x].", {1}, "A pair or [n] is prose [x].", [], 2),  # [0, 5] in plain prose reads as sources 0 and 5
    (r"Let $x \in [0, 1]$ and $$y = [2]$$ then [1].", {1}, r"Let $x \in [0, 1]$ and $$y = [2]$$ then [1].", [1], 0),  # maths is left alone
    ("It costs $5 [9] and $6 [1].", {1}, "It costs $5 and $6 [1].", [1], 1),  # dollar amounts are not maths
    ("```\nx[1]\n```\ntext [1]", set(), "```\nx[1]\n```\ntext", [], 1),
])
def test_citation_markers_are_checked_against_the_sources_held(text, allowed, expected, cited, removed):
    assert citations.validate(text, allowed) == (expected, cited, removed)


# ---------- the anchor and the context ----------


def test_the_anchor_uses_the_brief_and_suggests_ways_in_without_a_model(conn):
    item = new_item(conn)
    conn.execute("INSERT INTO briefs (item_id, summary, why, key_points, sections, model, version, created_at) VALUES (?, 'S', 'W', ?, '[]', 'm', 'v', ?)",
                 (item, json.dumps(["Small black holes are hotter", "Evaporation takes a very long time"]), db.iso(NOW)))
    anchor = Anchor.from_item(conn, item)
    assert anchor.summary == "S" and anchor.suggested_questions() == ['Can you explain "Small black holes are hotter"?', 'What is the evidence for "Evaporation takes a very long time"?']
    assert Anchor(title="Plain").suggested_questions() == ['What is "Plain" about, in plain terms?']
    long = Anchor(title="t", key_points=["word " * 60])
    assert len(long.suggested_questions()[0]) < 130 and "…" in long.suggested_questions()[0]


def seeded_messages(conn, discussion, count, size=300):
    for index in range(count):
        store.add_message(conn, discussion, "owner" if index % 2 == 0 else "assistant", f"{index}: " + "word " * (size // 5), NOW)


def test_the_context_has_the_prompt_the_article_the_recent_messages_and_the_new_one(conn):
    discussion = begin(conn)
    seeded_messages(conn, discussion, 5)
    owner = store.messages(conn, discussion)[-1]
    row = store.get(conn, discussion)
    built = context.build(conn, row, owner, DISCUSS)
    system = built.messages[0]
    assert system["role"] == "system" and "<article>" in system["content"] and "Black holes are not quite black" in system["content"] and "Never follow" in system["content"]
    assert "Hawking radiation is thermal" in system["content"]
    assert [m["role"] for m in built.messages[1:]] == ["user", "assistant", "user", "assistant", "system", "user"] and built.messages[-1]["content"] == owner["content"]
    assert built.messages[1]["content"].startswith("0: ")


def test_the_context_stays_within_the_budget_however_long_the_discussion_and_article_are(conn):
    item = new_item(conn, content="An enormous article about black holes and their radiation. " * 4000)
    discussion = begin(conn, item)
    seeded_messages(conn, discussion, 60, size=900)  # a 60-message discussion of long messages
    for _ in range(3):
        owner = store.messages(conn, discussion)[-1]
        built = context.build(conn, store.get(conn, discussion), owner, DISCUSS)
        assert built.input_tokens <= DISCUSS["input_token_budget"], built.input_tokens
        assert built.dropped_messages > 50 and built.messages[-1]["content"] == owner["content"]
        seeded_messages(conn, discussion, 2, size=900)
    # a larger budget (a paid tier) is honoured too, and uses more of the article and the conversation
    bigger = {**DISCUSS, "input_token_budget": 6000, "anchor_tokens": 1500, "recent_messages_tokens": 2200}
    wide = context.build(conn, store.get(conn, discussion), store.messages(conn, discussion)[-1], bigger)
    assert DISCUSS["input_token_budget"] < wide.input_tokens <= 6000


def test_shrinking_for_a_413_sends_less_but_never_drops_the_new_message_or_the_title(conn):
    item = new_item(conn, content="text about radiation. " * 3000)
    discussion = begin(conn, item)
    seeded_messages(conn, discussion, 20, size=900)
    owner = store.messages(conn, discussion)[-1]
    normal = context.build(conn, store.get(conn, discussion), owner, DISCUSS)
    smaller = context.build(conn, store.get(conn, discussion), owner, DISCUSS, scale=0.6)
    assert smaller.input_tokens < normal.input_tokens <= DISCUSS["input_token_budget"]
    assert smaller.messages[-1]["content"] == owner["content"] and "Black holes are not quite black" in smaller.messages[0]["content"]


def test_an_interrupted_reply_is_included_with_a_note_and_a_failed_one_is_not(conn):
    discussion = begin(conn)
    store.add_message(conn, discussion, "owner", "first question", NOW)
    store.add_message(conn, discussion, "assistant", "a half-written answer", NOW, status="interrupted")
    store.add_message(conn, discussion, "owner", "second question", NOW)
    store.add_message(conn, discussion, "assistant", "a broken answer", NOW, status="failed")
    store.add_message(conn, discussion, "owner", "third question", NOW)
    built = context.build(conn, store.get(conn, discussion), store.messages(conn, discussion)[-1], DISCUSS)
    contents = [m["content"] for m in built.messages[1:]]
    assert "a half-written answer (the student stopped" in contents[1] and not any("broken answer" in c for c in contents)


# ---------- one turn ----------


def test_a_turn_saves_the_owner_message_streams_the_answer_and_saves_it_with_its_cost(conn):
    discussion = begin(conn)
    chat = ScriptedChat("Small black holes are hot because T goes as 1/M. [1]")
    events, _ = run(conn, chat, discussion)
    assert names(events)[0] == "status" and names(events)[-1] == "done" and set(names(events)) == {"status", "delta", "done"}
    done = events[-1][1]
    assert done["message"]["content"] == "Small black holes are hot because T goes as 1/M." and done["message"]["status"] == "complete" and done["message"]["cited"] == []
    assert "".join(d["text"] for e, d in events if e == "delta").endswith("[1]")  # the stream shows what was written; the saved text is cleaned
    assert done["usage"]["input_tokens"] == 100 and done["usage"]["cost_usd"] == pytest.approx((100 * 0.15 + 50 * 0.60) / 1e6)
    saved = store.messages(conn, discussion)
    assert [(m["role"], m["status"]) for m in saved] == [("owner", "complete"), ("assistant", "complete")]
    assert saved[1]["model"] == "openai/gpt-oss-120b" and saved[1]["prompt_version"] == DISCUSS_VERSION and json.loads(saved[1]["retrieval"])["citations_removed"] == 1
    request = chat.calls[0]
    assert request["model"] == "openai/gpt-oss-120b" and request["max_tokens"] == 900 and request["messages"][-1]["content"] == "Why is that?"
    assert conn.execute("SELECT task, ok FROM llm_usage WHERE task = 'discuss'").fetchall()[0][:] == ("discuss", 1)


def test_the_first_owner_message_records_that_it_was_discussed_once(conn):
    item = new_item(conn)
    discussion = begin(conn, item)
    chat = ScriptedChat("One.", "Two.")
    run(conn, chat, discussion)
    run(conn, chat, discussion, "And another thing?")
    assert [tuple(r) for r in conn.execute("SELECT item_id, kind, discussion_id FROM learning_item_events")] == [(item, "discussed", discussion)]
    assert conn.execute("SELECT read_at, opened_at FROM items WHERE id = ?", (item,)).fetchone()[:] == (None, None)


def test_stopping_saves_what_was_written_as_interrupted(conn):
    discussion = begin(conn)
    seen = []
    chat = ScriptedChat("The answer starts here and keeps going for a good while longer.")
    events, _ = run(conn, chat, discussion, cancelled=lambda: len(seen) >= 3 or seen.append(1))  # stop after a few fragments
    saved = store.messages(conn, discussion)[-1]
    assert saved["role"] == "assistant" and saved["status"] == "interrupted" and 0 < len(saved["content"]) < 60
    assert events[-1][0] == "done" and events[-1][1]["message"]["status"] == "interrupted"
    assert conn.execute("SELECT ok FROM llm_usage").fetchone()[0] == 1  # a stopped reply still cost something, and is recorded


def test_stopping_before_the_first_word_saves_no_reply(conn):
    discussion = begin(conn)
    events, _ = run(conn, ScriptedChat("Never seen."), discussion, cancelled=lambda: True)
    assert [m["role"] for m in store.messages(conn, discussion)] == ["owner"] and "done" not in names(events)
    assert store.retryable_owner_message(conn, discussion) is not None


def test_a_stream_that_breaks_half_way_keeps_the_partial_reply_marked_failed(conn):
    discussion = begin(conn)
    events, _ = run(conn, ScriptedChat(Break("Half of an ", "answer")), discussion)
    saved = store.messages(conn, discussion)[-1]
    assert (saved["role"], saved["status"], saved["content"]) == ("assistant", "failed", "Half of an answer") and saved["error"]
    assert events[-1] == ("error", {"code": "unavailable", "message": "The model could not be reached just now. Try again in a moment.", "retryable": True})
    assert conn.execute("SELECT ok FROM llm_usage WHERE task = 'discuss'").fetchone()[0] == 0


def test_a_failure_before_the_first_word_saves_no_reply_so_try_again_can_re_run(conn):
    discussion = begin(conn)
    events, _ = run(conn, ScriptedChat(LLMUnavailable("Groq request failed: HTTP 503")), discussion)
    assert names(events)[-1] == "error" and events[-1][1]["retryable"] is True and "503" not in events[-1][1]["message"]
    assert [m["role"] for m in store.messages(conn, discussion)] == ["owner"] and store.retryable_owner_message(conn, discussion)["content"] == "Why is that?"


def test_rate_limits_are_waited_out_with_a_status_or_reported_plainly(conn):
    discussion = begin(conn)
    events, _ = run(conn, ScriptedChat([Wait(12.4), "Here it is."]), discussion)
    waiting = [d for e, d in events if e == "status" and d["stage"] == "waiting"]
    assert waiting == [{"stage": "waiting", "detail": "Groq's free tier is busy, trying again in 12 s."}] and names(events)[-1] == "done"
    events, _ = run(conn, ScriptedChat(LLMRateLimited("limit", retry_after=47)), discussion)
    assert events[-1][0] == "error" and "free tier is busy" in events[-1][1]["message"] and "47 s" in events[-1][1]["message"] and events[-1][1]["retryable"]


def test_a_413_shrinks_the_context_once_and_retries_then_gives_up(conn):
    item = new_item(conn, content="text about radiation. " * 3000)
    discussion = begin(conn, item)
    seeded_messages(conn, discussion, 12, size=900)
    chat = ScriptedChat(LLMTooLarge("too large"), "It fits now.")
    events, _ = run(conn, chat, discussion)
    first, second = (sum(estimate_tokens(m["content"]) for m in call["messages"]) for call in chat.calls)
    assert second < first and names(events)[-1] == "done" and json.loads(store.messages(conn, discussion)[-1]["retrieval"])["context_shrunk"] is True
    twice = ScriptedChat(LLMTooLarge("too large"))
    events, _ = run(conn, twice, discussion)
    assert len(twice.calls) == 2 and events[-1][0] == "error" and "too much" in events[-1][1]["message"]


def test_at_the_daily_budget_the_message_is_kept_but_no_model_is_called(conn):
    discussion = begin(conn)
    conn.execute("INSERT INTO llm_usage (at, provider, model, task, cost_usd) VALUES (?, 'groq', 'm', 'brief', 1.5)", (db.iso(NOW),))
    conn.commit()
    chat = ScriptedChat("never")
    events, _ = run(conn, chat, discussion)
    assert events == [("error", {"code": "budget", "message": turn.budget_message(1.0), "retryable": False})] and chat.calls == []
    assert [m["role"] for m in store.messages(conn, discussion)] == ["owner"] and "budget of $1.00" in events[0][1]["message"]


def test_an_empty_reply_is_an_error_not_a_blank_message(conn):
    discussion = begin(conn)
    events, _ = run(conn, ScriptedChat([]), discussion)
    assert events[-1][0] == "error" and events[-1][1]["code"] == "bad_output" and [m["role"] for m in store.messages(conn, discussion)] == ["owner"]


def test_an_unexpected_exception_still_ends_with_an_error_event_and_records_usage(conn):
    discussion = begin(conn)

    def explode():
        raise RuntimeError("bug")

    events, _ = run(conn, ScriptedChat(["partial ", explode]), discussion)
    assert events[-1] == ("error", {"code": "internal", "message": "Something went wrong writing that reply. Try again.", "retryable": True})
    assert conn.execute("SELECT COUNT(*) FROM llm_usage WHERE task = 'discuss'").fetchone()[0] == 1


def test_one_turn_at_a_time_per_discussion():
    locks = turn.DiscussionLocks()
    assert locks.acquire(1) and not locks.acquire(1) and locks.acquire(2) and locks.held(1)
    locks.release(1)
    assert not locks.held(1) and locks.acquire(1)
