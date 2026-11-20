"""The Discussions HTTP API: create, read, change, delete (with its confirmation rule) and the streamed turn."""

import asyncio
import json
import threading
import time

import pytest

from pia.discuss import store, turn
from pia.discuss.anchor import Anchor
from pia.intel.usage import ModelConfig
from pia.llm.client import LLMUnavailable
from pia.server import auth
from tests.discuss_helpers import BASE, discussion_world, kinds, parse_sse, say, start
from tests.platform_helpers import NOW, Break, Wait


@pytest.fixture
def world(tmp_path):
    return discussion_world(tmp_path, "A clear answer about black holes.")


def rows(world, sql, *params):
    return [tuple(row) for row in world["conn"].execute(sql, params)]


# ---------- availability ----------


def test_the_bootstrap_says_whether_discussions_are_available(world, tmp_path):
    assert world["client"].get("/api/bootstrap").json()["discussions"] == {"enabled": True, "speech": True}
    off = discussion_world(tmp_path / "off", key=None)
    assert off["client"].get("/api/bootstrap").json()["discussions"]["enabled"] is False


def test_without_a_model_nothing_can_start_or_send(tmp_path):
    off = discussion_world(tmp_path / "off", key=None)
    assert off["client"].post(f"/api/items/{off['unread']}/discussions", json={}).status_code == 503
    # a discussion that already exists can still be read, but not continued
    discussion = store.create(off["conn"], Anchor.from_item(off["conn"], off["unread"]), NOW)
    assert off["client"].get(f"/api/discussions/{discussion}").status_code == 200
    assert off["client"].post(f"/api/discussions/{discussion}/messages", json={"text": "hi"}).status_code == 503


# ---------- create, list, read ----------


def test_creating_a_discussion_returns_it_empty_with_suggestions_and_changes_no_read_state(world):
    unread_before = rows(world, "SELECT read_at, opened_at FROM items WHERE id = ?", world["unread"])
    read_before = rows(world, "SELECT read_at, opened_at FROM items WHERE id = ?", world["read"])
    created = world["client"].post(f"/api/items/{world['unread']}/discussions", json={})
    assert created.status_code == 201
    shape = created.json()
    assert shape["title"] == "Black holes are not quite black" and shape["messages"] == [] and shape["sources"] == [] and shape["record"] is None
    assert shape["origin"] == "item" and shape["item_id"] == world["unread"] and shape["can_speak"] is True and shape["suggested"]
    assert world["client"].post(f"/api/items/{world['read']}/discussions", json={}).status_code == 201
    assert rows(world, "SELECT read_at, opened_at FROM items WHERE id = ?", world["unread"]) == unread_before
    assert rows(world, "SELECT read_at, opened_at FROM items WHERE id = ?", world["read"]) == read_before
    assert unread_before == [(None, None)] and read_before[0][0] is not None
    assert world["client"].post("/api/items/9999/discussions", json={}).status_code == 404


def test_listing_for_an_item_returns_its_active_discussions_most_recent_first(world):
    first, second = start(world), start(world)
    store.add_message(world["conn"], first, "owner", "hello", NOW.replace(hour=15))
    listing = world["client"].get(f"/api/items/{world['unread']}/discussions").json()["discussions"]
    assert [d["id"] for d in listing] == [first, second] and listing[0]["message_count"] == 1 and listing[0]["has_record"] is False
    assert set(listing[0]) == {"id", "title", "origin", "item_id", "anchor", "status", "message_count", "last_message_at", "created_at", "has_record"}
    world["client"].patch(f"/api/discussions/{second}", json={"status": "archived"})
    assert [d["id"] for d in world["client"].get(f"/api/items/{world['unread']}/discussions").json()["discussions"]] == [first]
    assert world["client"].get("/api/items/9999/discussions").status_code == 404
    assert world["client"].get(f"/api/items/{world['read']}/discussions").json() == {"discussions": []}


def test_unknown_discussions_are_404_everywhere(world):
    client = world["client"]
    assert client.get("/api/discussions/99").status_code == 404 and client.patch("/api/discussions/99", json={"title": "x"}).status_code == 404
    assert client.get("/api/discussions/99/deletion-impact").status_code == 404 and client.delete("/api/discussions/99?confirm=true").status_code == 404
    assert client.post("/api/discussions/99/messages", json={"text": "hi"}).status_code == 404 and client.post("/api/discussions/99/retry", json={}).status_code == 404


# ---------- a turn ----------


def test_a_turn_streams_owner_status_deltas_and_done_and_the_discussion_remembers_it(world):
    discussion = start(world)
    response, events = say(world, discussion, "Why are small black holes hot?")
    assert response.headers["content-type"].startswith("text/event-stream") and response.headers["cache-control"] == "no-store"
    assert kinds(events)[:2] == ["owner", "status"] and kinds(events)[-1] == "done" and set(kinds(events)) == {"owner", "status", "delta", "done"}
    assert events[0][1]["content"] == "Why are small black holes hot?" and events[0][1]["role"] == "owner" and events[1][1]["stage"] == "writing"
    streamed = "".join(data["text"] for name, data in events if name == "delta")
    assert streamed == "A clear answer about black holes." == events[-1][1]["message"]["content"]
    shape = world["client"].get(f"/api/discussions/{discussion}").json()
    assert [(m["role"], m["status"]) for m in shape["messages"]] == [("owner", "complete"), ("assistant", "complete")] and shape["message_count"] == 2 and shape["suggested"] == []
    assert world["chat"].calls[0]["messages"][-1] == {"role": "user", "content": "Why are small black holes hot?"}


def test_messages_leave_read_state_alone_and_write_exactly_one_discussed_row(world):
    client = world["client"]
    discussions = {key: start(world, key) for key in ("unread", "read")}
    assert rows(world, "SELECT COUNT(*) FROM learning_item_events") == [(0,)]  # an empty discussion records nothing
    before = rows(world, "SELECT id, read_at, opened_at, saved_at, dismissed_at FROM items ORDER BY id")
    for key, discussion in discussions.items():
        say(world, discussion, "first message")
        say(world, discussion, "second message")
    assert rows(world, "SELECT id, read_at, opened_at, saved_at, dismissed_at FROM items ORDER BY id") == before
    assert rows(world, "SELECT item_id, kind, discussion_id FROM learning_item_events ORDER BY item_id") == [
        (world["unread"], "discussed", discussions["unread"]), (world["read"], "discussed", discussions["read"])]
    assert rows(world, "SELECT COUNT(*) FROM learning_item_events WHERE kind = 'read'") == [(0,)]
    assert client.get(f"/api/items/{world['unread']}").json()["read"] is False


def test_a_second_discussion_on_the_same_item_is_independent(world):
    first, second = start(world), start(world)
    say(world, first, "about temperature")
    say(world, second, "about entropy")
    shapes = [world["client"].get(f"/api/discussions/{d}").json() for d in (first, second)]
    assert [[m["content"] for m in s["messages"] if m["role"] == "owner"] for s in shapes] == [["about temperature"], ["about entropy"]]
    # the second discussion's request carries none of the first's messages
    assert all("temperature" not in str(message["content"]) for message in world["chat"].calls[1]["messages"][1:])


def test_invalid_messages_are_refused_before_anything_is_saved(world):
    discussion = start(world)
    client = world["client"]
    for body in ({"text": ""}, {"text": "   \n"}, {"text": "x" * 8001}, {"text": "hi", "input_mode": "telepathy"}, {}):
        assert client.post(f"/api/discussions/{discussion}/messages", json=body).status_code == 422
    assert rows(world, "SELECT COUNT(*) FROM discussion_messages") == [(0,)]
    response, events = say(world, discussion, "  padded  ", input_mode="voice")
    assert events[0][1]["content"] == "padded" and events[0][1]["input_mode"] == "voice" and kinds(events)[-1] == "done"
    assert say(world, discussion, "x" * 8000)[0].status_code == 200


def test_a_second_send_while_a_reply_is_being_written_is_a_409(tmp_path):
    started, release = threading.Event(), threading.Event()

    def hold():
        started.set()
        release.wait(5)

    world = discussion_world(tmp_path, ["First ", hold, "answer."], "Second answer.")
    discussion = start(world)
    results = {}
    worker = threading.Thread(target=lambda: results.update(first=say(world, discussion, "one")))
    worker.start()
    assert started.wait(5)
    blocked = world["client"].post(f"/api/discussions/{discussion}/messages", json={"text": "two"})
    assert blocked.status_code == 409 and blocked.json()["detail"] == "A reply is still being written."
    assert world["client"].post(f"/api/discussions/{discussion}/retry", json={}).status_code == 409
    assert world["client"].delete(f"/api/discussions/{discussion}?confirm=true").status_code == 409  # not while it is being written
    release.set()
    worker.join(5)
    assert kinds(results["first"][1])[-1] == "done" and not turn.LOCKS.held(discussion)
    assert kinds(say(world, discussion, "two")[1])[-1] == "done"  # the lock is released afterwards
    assert rows(world, "SELECT COUNT(*) FROM discussion_messages WHERE role = 'owner'") == [(2,)]  # the refused message was not saved


def test_closing_the_page_mid_reply_saves_what_was_written_as_interrupted(tmp_path):
    """Drive the ASGI app directly and disconnect after a few fragments: TestClient cannot hang up part-way."""
    slow = ["fragment-%d " % i for i in range(60)]
    script = [item for fragment in slow for item in (lambda: time.sleep(0.03), fragment)]
    world = discussion_world(tmp_path, script)
    discussion = start(world)

    async def drive():
        sent_body = False
        hangup = asyncio.Event()
        seen = {"deltas": 0}

        async def receive():
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": json.dumps({"text": "tell me more"}).encode(), "more_body": False}
            await hangup.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.body":
                seen["deltas"] += message.get("body", b"").count(b"event: delta")
                if seen["deltas"] >= 3:
                    hangup.set()

        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1", "method": "POST", "scheme": "http", "root_path": "",
                 "path": f"/api/discussions/{discussion}/messages", "raw_path": b"", "query_string": b"", "client": ("127.0.0.1", 5000), "server": ("127.0.0.1", 80),
                 "headers": [(b"host", b"127.0.0.1"), (b"content-type", b"application/json")]}
        await world["app"](scope, receive, send)

    asyncio.run(drive())
    for _ in range(100):  # the turn finishes on its own thread
        if not turn.LOCKS.held(discussion):
            break
        time.sleep(0.05)
    assert not turn.LOCKS.held(discussion)
    saved = store.messages(world["conn"], discussion)
    assert [m["role"] for m in saved] == ["owner", "assistant"] and saved[1]["status"] == "interrupted"
    assert saved[1]["content"].startswith("fragment-0 ") and "fragment-59" not in saved[1]["content"]
    assert rows(world, "SELECT ok FROM llm_usage") == [(1,)]
    assert world["client"].get(f"/api/discussions/{discussion}").json()["messages"][1]["status"] == "interrupted"


def test_a_broken_stream_keeps_the_partial_text_and_try_again_completes_it(tmp_path):
    world = discussion_world(tmp_path, Break("Half of ", "an answer"), "The whole answer.")
    discussion = start(world)
    response, events = say(world, discussion, "question")
    assert kinds(events)[-1] == "error" and events[-1][1]["code"] == "unavailable" and events[-1][1]["retryable"] is True
    broken = world["client"].get(f"/api/discussions/{discussion}").json()["messages"]
    assert [(m["role"], m["status"], m["content"]) for m in broken] == [("owner", "complete", "question"), ("assistant", "failed", "Half of an answer")]
    assert broken[1]["error"]
    retry = world["client"].post(f"/api/discussions/{discussion}/retry", json={})
    events = parse_sse(retry.text)
    assert kinds(events)[0] == "status" and kinds(events)[-1] == "done" and "owner" not in kinds(events)  # the owner's message is not duplicated
    messages = world["client"].get(f"/api/discussions/{discussion}").json()["messages"]
    assert [(m["role"], m["status"]) for m in messages] == [("owner", "complete"), ("assistant", "complete")]  # the failed reply is hidden now
    assert rows(world, "SELECT COUNT(*) FROM discussion_messages WHERE status = 'failed'") == [(1,)]  # but kept
    assert rows(world, "SELECT COUNT(*) FROM discussion_messages WHERE role = 'owner'") == [(1,)]
    assert world["client"].post(f"/api/discussions/{discussion}/retry", json={}).status_code == 409  # nothing left to retry


def test_a_failure_before_the_first_word_leaves_only_the_owner_message_and_can_be_retried(tmp_path):
    world = discussion_world(tmp_path, LLMUnavailable("Groq request failed: HTTP 503"), "Now it works.")
    discussion = start(world)
    _, events = say(world, discussion, "question")
    assert kinds(events) == ["owner", "status", "error"] and events[-1][1]["retryable"] is True
    assert [m["role"] for m in world["client"].get(f"/api/discussions/{discussion}").json()["messages"]] == ["owner"]
    assert kinds(parse_sse(world["client"].post(f"/api/discussions/{discussion}/retry", json={}).text))[-1] == "done"
    assert [m["role"] for m in world["client"].get(f"/api/discussions/{discussion}").json()["messages"]] == ["owner", "assistant"]


def test_a_rate_limit_wait_is_reported_as_a_status_event(tmp_path):
    world = discussion_world(tmp_path, [Wait(9), "After the wait."])
    _, events = say(world, start(world), "hello")
    assert ("status", {"stage": "waiting", "detail": "Groq's free tier is busy, trying again in 9 s."}) in events and kinds(events)[-1] == "done"


def test_the_daily_budget_refuses_the_reply_but_keeps_the_owner_message(tmp_path):
    world = discussion_world(tmp_path, "unused")
    discussion = start(world)
    world["conn"].execute("INSERT INTO llm_usage (at, provider, model, task, cost_usd) VALUES (?, 'groq', 'm', 'assess', 2.0)", (NOW.isoformat(),))
    world["conn"].commit()
    _, events = say(world, discussion, "still there?")
    assert kinds(events) == ["owner", "error"] and events[-1][1]["code"] == "budget" and "budget of $1.00" in events[-1][1]["message"] and world["chat"].calls == []
    assert world["client"].get(f"/api/discussions/{discussion}").json()["messages"][0]["content"] == "still there?"


def test_citation_markers_are_stripped_because_no_sources_exist_yet(tmp_path):
    world = discussion_world(tmp_path, "It is established [1] and well known [2, 3].")
    _, events = say(world, start(world), "is it true?")
    assert events[-1][1]["message"]["content"] == "It is established and well known." and events[-1][1]["message"]["cited"] == []


def test_usage_is_recorded_and_priced_for_the_system_page(tmp_path):
    world = discussion_world(tmp_path, "Answer.", config=ModelConfig.load())
    _, events = say(world, start(world), "hello")
    assert events[-1][1]["usage"]["cost_usd"] > 0
    assert rows(world, "SELECT task, model, unit FROM llm_usage WHERE task = 'discuss'") == [("discuss", "openai/gpt-oss-120b", "tokens")]
    assert world["client"].get("/api/system").json()["usage"]["by_task"][0]["task"] == "discuss"


# ---------- change, archive ----------


def test_rename_archive_and_speak_preferences(world):
    discussion = start(world)
    client = world["client"]
    changed = client.patch(f"/api/discussions/{discussion}", json={"title": "  My own   title "}).json()
    assert changed["title"] == "My own title" and rows(world, "SELECT title_source FROM discussions") == [("owner",)]
    assert client.patch(f"/api/discussions/{discussion}", json={"title": "   "}).status_code == 422
    assert client.patch(f"/api/discussions/{discussion}", json={"status": "deleted"}).status_code == 422
    assert client.patch(f"/api/discussions/{discussion}", json={"speak": True}).json()["speak"] is True
    assert client.patch(f"/api/discussions/{discussion}", json={"speak": None}).json()["speak"] is None
    assert client.patch(f"/api/discussions/{discussion}", json={"status": "archived"}).json()["status"] == "archived"
    blocked = client.post(f"/api/discussions/{discussion}/messages", json={"text": "hi"})
    assert blocked.status_code == 409 and "archived" in blocked.json()["detail"]
    assert client.patch(f"/api/discussions/{discussion}", json={"status": "active"}).json()["status"] == "active"
    assert kinds(say(world, discussion)[1])[-1] == "done"


# ---------- deleting ----------


def test_delete_needs_explicit_confirmation_and_then_removes_the_discussion_and_what_was_learned_from_it(world):
    discussion = start(world)
    say(world, discussion, "hello")
    conn = world["conn"]
    conn.execute("INSERT INTO concepts (id, slug, name, created_at) VALUES (1, 'c', 'C', ?)", (NOW.isoformat(),))
    conn.execute("INSERT INTO concept_events (concept_id, kind, discussion_id, note, created_at) VALUES (1, 'understood', ?, 'n', ?)", (discussion, NOW.isoformat()))
    conn.execute("INSERT INTO learning_item_events (item_id, kind, seconds, created_at) VALUES (?, 'read', 90, ?)", (world["unread"], NOW.isoformat()))
    conn.commit()
    client = world["client"]
    impact = client.get(f"/api/discussions/{discussion}/deletion-impact").json()
    assert impact["messages"] == 2 and impact["understood"] == 1 and impact["items_discussed"] == [{"id": world["unread"], "title": "Black holes are not quite black"}]
    signals = rows(world, "SELECT COUNT(*) FROM events WHERE kind = 'discuss'")
    for url in (f"/api/discussions/{discussion}", f"/api/discussions/{discussion}?confirm=false", f"/api/discussions/{discussion}?confirm=0"):
        refused = client.delete(url)
        assert refused.status_code == 400 and "confirm=true" in refused.json()["detail"]
    assert client.get(f"/api/discussions/{discussion}").status_code == 200 and rows(world, "SELECT COUNT(*) FROM concept_events") == [(1,)]
    assert client.delete(f"/api/discussions/{discussion}?confirm=true").status_code == 204
    assert client.get(f"/api/discussions/{discussion}").status_code == 404
    assert rows(world, "SELECT COUNT(*) FROM discussion_messages") == [(0,)] and rows(world, "SELECT COUNT(*) FROM concepts") == [(0,)]
    assert rows(world, "SELECT kind FROM learning_item_events") == [("read",)]  # reader-time evidence stays, the `discussed` row went
    assert rows(world, "SELECT COUNT(*) FROM events WHERE kind = 'discuss'") == signals  # the feed signal stays
    assert client.delete(f"/api/discussions/{discussion}?confirm=true").status_code == 404


# ---------- the security rules the new endpoints inherit ----------


def test_cross_origin_posts_are_refused_and_a_password_protects_every_endpoint(world):
    discussion = start(world)
    client = world["client"]
    for path, method in ((f"/api/discussions/{discussion}/messages", "post"), (f"/api/discussions/{discussion}/retry", "post"), (f"/api/items/{world['unread']}/discussions", "post")):
        refused = getattr(client, method)(path, json={"text": "hi"}, headers={"Origin": "https://evil.example"})
        assert refused.status_code == 403
    assert client.delete(f"/api/discussions/{discussion}?confirm=true", headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.get(f"/api/discussions/{discussion}").status_code == 200
    auth.set_password(world["conn"], "correct horse battery")
    for response in (client.get(f"/api/discussions/{discussion}"), client.post(f"/api/discussions/{discussion}/messages", json={"text": "hi"}),
                     client.delete(f"/api/discussions/{discussion}?confirm=true"), client.get(f"/api/items/{world['unread']}/discussions")):
        assert response.status_code == 401
    assert rows(world, "SELECT COUNT(*) FROM discussions") == [(1,)]
    client.post("/api/login", json={"password": "correct horse battery"})
    assert client.get(f"/api/discussions/{discussion}").status_code == 200
