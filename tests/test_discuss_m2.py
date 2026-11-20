"""Discussions milestone 2: search and the Library list, model-written titles, rolling summaries, long discussions."""

import json
import re
from datetime import timedelta

import pytest

from pia.discuss import context, store, summary, title, turn
from pia.discuss.anchor import Anchor
from pia.intel.usage import Meter, ModelConfig
from pia.llm.client import LLMUnavailable
from tests.discuss_helpers import discussion_world, kinds, say, start
from tests.platform_helpers import NOW, ScriptedLLM, add_item, add_source, make_db

CONFIG = ModelConfig(prices={"openai/gpt-oss-20b": {"provider": "groq", "input": 0.075, "output": 0.30}, "openai/gpt-oss-120b": {"provider": "groq", "input": 0.15, "output": 0.60}})
DISCUSS = CONFIG.discuss
LONG = "word " * 100  # about 140 tokens


@pytest.fixture
def conn():
    connection = make_db()
    add_source(connection, "AI Lab", domains=("ai",))
    return connection


def begin(conn, title_text="Black holes are not quite black"):
    return store.create(conn, Anchor.from_item(conn, add_item(conn, title_text, content="Hawking radiation is thermal emission. " * 40)), NOW)


def talk(conn, discussion, count, size=500, first=None):
    """`count` alternating owner and assistant messages of about `size` characters."""
    for index in range(count):
        text = (first if (index == 0 and first) else f"{index}: ") + "word " * (size // 5)
        store.add_message(conn, discussion, "owner" if index % 2 == 0 else "assistant", text, NOW)


def meter_for(*responses):
    llm = ScriptedLLM(*responses)
    return Meter(llm, CONFIG, clock=lambda: NOW), llm


# ---------- search ----------


def test_search_finds_titles_and_messages_by_every_word_and_a_last_word_prefix(conn):
    one, two, three = begin(conn), begin(conn, "Nash equilibria in market making"), begin(conn, "Prime numbers and proofs")
    store.add_message(conn, one, "owner", "Why does evaporation speed up as the hole shrinks?", NOW)
    store.add_message(conn, two, "owner", "Is a mixed strategy always available?", NOW)
    ids = lambda **kw: [row["id"] for row in store.search(conn, **kw)["discussions"]]  # noqa: E731
    assert ids(q="nash") == [two] and ids(q="evapor") == [one] and ids(q="strategy mixed") == [two]  # message words, any order, a prefix, stemming
    assert ids(q="black") == [one] and ids(q="hole nash") == []  # every word must match
    assert sorted(ids()) == sorted([one, two, three]) and store.search(conn, q="nash")["total"] == 1
    assert ids(q="NASH   ") == [two]


def test_search_orders_the_list_by_latest_activity_and_pages_with_a_total(conn):
    first = begin(conn, "First")
    second = begin(conn, "Second")
    store.add_message(conn, first, "owner", "hello", NOW + timedelta(minutes=5))  # most recent message: First leads
    page = store.search(conn, limit=1)
    assert [r["id"] for r in page["discussions"]] == [first] and page["total"] == 2
    assert [r["id"] for r in store.search(conn, limit=1, offset=1)["discussions"]] == [second]
    assert store.search(conn, limit=1000)["discussions"] and store.search(conn, limit=-5, offset=-9)["total"] == 2  # clamped, never an error


def test_search_filters_by_status_and_archive_is_reversible(conn):
    kept, shelved = begin(conn), begin(conn, "Shelved idea")
    store.set_status(conn, shelved, "archived")
    ids = lambda status, q="": [r["id"] for r in store.search(conn, q=q, status=status)["discussions"]]  # noqa: E731
    assert ids("active") == [kept] and ids("archived") == [shelved] and sorted(ids("all")) == sorted([kept, shelved])
    assert ids("all", "shelved") == [shelved] and ids("active", "shelved") == []
    store.set_status(conn, shelved, "active")
    assert sorted(ids("active")) == sorted([kept, shelved])
    with pytest.raises(ValueError):
        store.search(conn, status="deleted")


HOSTILE = ['"', '""', "'", "*", "**", "(", ")", ")(", "NEAR(", "NEAR(a b)", "a AND", "AND OR NOT", "NOT", "title:black", "{title}: x", "body : y", "^black", "-black", "+",
           "black*", "bl*ck", "\\", "%", "_", "; DROP TABLE discussions;--", "' OR 1=1 --", "\x00", "\n\t", "💥", "日本語", "a" * 5000, "black " * 400, ":", "-", "?*", "[", "]"]


@pytest.mark.parametrize("q", HOSTILE)
def test_hostile_search_text_is_never_read_as_query_syntax_and_never_raises(conn, q):
    discussion = begin(conn)
    store.add_message(conn, discussion, "owner", "Why does evaporation speed up?", NOW)
    result = store.search(conn, q=q)
    assert set(result) == {"discussions", "total"} and result["total"] == len(result["discussions"])
    assert conn.execute("SELECT COUNT(*) FROM discussions").fetchone()[0] == 1  # nothing was executed


def test_text_with_no_searchable_word_matches_nothing_rather_than_everything(conn):
    begin(conn)
    assert store.search(conn, q="***") == {"discussions": [], "total": 0}


def test_the_list_endpoint_searches_filters_and_refuses_unknown_statuses(tmp_path):
    world = discussion_world(tmp_path, "An answer about evaporation.")
    client = world["client"]
    first, second = start(world), start(world, "read")
    say(world, first, "How fast is evaporation?")
    listing = client.get("/api/discussions").json()
    assert listing["total"] == 2 and {d["id"] for d in listing["discussions"]} == {first, second}
    assert set(listing["discussions"][0]) == {"id", "title", "origin", "item_id", "anchor", "status", "message_count", "last_message_at", "created_at", "has_record"}
    assert [d["id"] for d in client.get("/api/discussions", params={"q": "evaporation"}).json()["discussions"]] == [first]
    assert client.get("/api/discussions", params={"q": '"; NEAR('}).status_code == 200
    assert client.get("/api/discussions", params={"status": "nonsense"}).status_code == 422
    assert client.patch(f"/api/discussions/{second}", json={"status": "archived"}).json()["status"] == "archived"
    assert [d["id"] for d in client.get("/api/discussions").json()["discussions"]] == [first]
    assert [d["id"] for d in client.get("/api/discussions", params={"status": "archived"}).json()["discussions"]] == [second]
    assert client.patch(f"/api/discussions/{second}", json={"status": "active"}).json()["status"] == "active"
    assert client.get("/api/discussions", params={"status": "archived"}).json()["total"] == 0
    assert client.get("/api/discussions", params={"limit": 0, "offset": -3}).status_code == 200


# ---------- titles ----------


def test_clean_title_keeps_one_short_plain_line():
    assert title.clean_title('  "Why small black holes run hot."  ') == "Why small black holes run hot"
    assert title.clean_title("one two three four five six seven eight nine ten") == "one two three four five six seven eight"
    assert title.clean_title("Line one\nline two") == "Line one line two" and title.clean_title("# Heading idea") == "Heading idea"
    assert title.clean_title(None) == "" and title.clean_title(7) == "" and title.clean_title("  ...  ") == ""
    assert len(title.clean_title("x" * 500)) <= title.TITLE_CHARS


def first_exchange(world, discussion, text="Why are small black holes hot?"):
    response, events = say(world, discussion, text)
    assert turn.FOLLOWUPS.wait()
    return events


def test_a_title_is_written_once_after_the_first_complete_exchange_metered_as_its_own_task(tmp_path):
    world = discussion_world(tmp_path, "T goes as 1/M.", json=[{"title": '"Why small black holes run hot."'}, {"title": "Never used"}])
    discussion = start(world)
    events = first_exchange(world, discussion)
    assert kinds(events)[-2:] == ["done", "title"] and events[-1][1] == {"title": "Why small black holes run hot"}
    row = world["conn"].execute("SELECT title, title_source FROM discussions WHERE id = ?", (discussion,)).fetchone()
    assert tuple(row) == ("Why small black holes run hot", "model")
    request = world["json"].calls[0]
    assert request["retries"] == 0  # a title never keeps the stream open through rate-limit waits
    assert request["model"] == "openai/gpt-oss-20b" and request["schema"]["required"] == ["title"] and "Why are small black holes hot?" in request["user"]
    usage = world["conn"].execute("SELECT task, model, ok FROM llm_usage WHERE task != 'discuss_route' ORDER BY id").fetchall()  # the unscripted router is a recorded, failed call
    assert [tuple(r) for r in usage] == [("discuss", "openai/gpt-oss-120b", 1), ("discuss_title", "openai/gpt-oss-20b", 1)]
    assert world["client"].get(f"/api/discussions/{discussion}").json()["title"] == "Why small black holes run hot"
    again = first_exchange(world, discussion, "And why does it end?")  # only the first exchange names the discussion
    assert "title" not in kinds(again) and len(world["json"].calls) == 1
    # and the search finds it by the new title
    assert [d["id"] for d in world["client"].get("/api/discussions", params={"q": "run hot"}).json()["discussions"]] == [discussion]


def test_a_title_the_owner_chose_is_never_replaced(tmp_path):
    world = discussion_world(tmp_path, "An answer.", json=[{"title": "A model title"}])
    discussion = start(world)
    assert world["client"].patch(f"/api/discussions/{discussion}", json={"title": "My own title"}).status_code == 200
    events = first_exchange(world, discussion)
    assert "title" not in kinds(events) and world["json"].calls == []  # not even asked
    assert world["client"].get(f"/api/discussions/{discussion}").json()["title"] == "My own title"


def test_a_rename_that_lands_while_the_model_title_is_being_written_wins(conn):
    discussion = begin(conn)
    store.rename(conn, discussion, "Mine")
    assert store.set_model_title(conn, discussion, "Model's") is False
    assert store.get(conn, discussion)["title"] == "Mine" and store.get(conn, discussion)["title_source"] == "owner"
    other = begin(conn)
    assert store.set_model_title(conn, other, "Model's") is True and store.get(conn, other)["title_source"] == "model"
    assert store.set_model_title(conn, other, "Another") is False  # a model title is not rewritten either


def test_title_failures_and_unusable_titles_leave_everything_as_it_was(tmp_path):
    for response in (LLMUnavailable("down"), {"title": "   "}, {"nothing": 1}, {"title": 42}):
        world = discussion_world(tmp_path / re.sub(r"\W", "", repr(response))[:20], "An answer.", json=[response])
        discussion = start(world)
        events = first_exchange(world, discussion)
        assert kinds(events)[-1] == "done" and "title" not in kinds(events)
        assert tuple(world["conn"].execute("SELECT title, title_source FROM discussions").fetchone()) == ("Black holes are not quite black", "anchor")


def test_a_stopped_first_reply_does_not_name_the_discussion_yet(conn):
    discussion = begin(conn)
    store.add_message(conn, discussion, "owner", "q", NOW)
    store.add_message(conn, discussion, "assistant", "half", NOW, status="interrupted")
    assert title.wanted(conn, discussion) is False
    store.add_message(conn, discussion, "assistant", "whole", NOW)
    assert title.wanted(conn, discussion) is True


# ---------- the rolling summary ----------


def test_nothing_is_summarised_until_the_uncovered_messages_outgrow_the_recent_share(conn):
    discussion = begin(conn)
    talk(conn, discussion, 6, size=400)
    meter, llm = meter_for({"summary": "Earlier notes that are long enough."})
    assert summary.update(conn, meter, CONFIG, discussion, lambda: NOW) is False and llm.calls == []
    talk(conn, discussion, 14, size=400)
    assert summary.update(conn, meter, CONFIG, discussion, lambda: NOW) is True and len(llm.calls) == 1


def test_a_summary_covers_the_oldest_half_and_keeps_the_newest_messages_out_of_it(conn):
    discussion = begin(conn)
    talk(conn, discussion, 20, size=500)
    ids = [m["id"] for m in store.messages(conn, discussion)]
    meter, llm = meter_for({"summary": "The student asked about early evaporation and was told T goes as 1/M."})
    assert summary.update(conn, meter, CONFIG, discussion, lambda: NOW)
    row = store.get(conn, discussion)
    assert row["summary"].startswith("The student asked") and ids[0] < row["summary_upto"] < ids[-2]
    request = llm.calls[0]
    assert request["model"] == "openai/gpt-oss-20b" and request["schema"]["required"] == ["summary"] and "(none yet)" in request["user"]
    assert "0: word" in request["user"] and "19: word" not in request["user"]
    assert conn.execute("SELECT task, model FROM llm_usage").fetchall()[0][:] == ("discuss_summary", "openai/gpt-oss-20b")


def test_each_update_is_cumulative_so_early_context_survives(conn):
    discussion = begin(conn)
    talk(conn, discussion, 20, size=500, first="ZEBRA-7 is my favourite example. ")
    meter, llm = meter_for({"summary": "Student likes the ZEBRA-7 example."}, {"summary": "Student likes the ZEBRA-7 example. Then asked about entropy."})
    assert summary.update(conn, meter, CONFIG, discussion, lambda: NOW)
    first_reach = store.get(conn, discussion)["summary_upto"]
    talk(conn, discussion, 14, size=500)
    assert summary.update(conn, meter, CONFIG, discussion, lambda: NOW)
    second = llm.calls[1]["user"]
    assert "Student likes the ZEBRA-7 example." in second.split("<next_stretch>")[0]  # the previous notes go in
    assert "ZEBRA-7 is my favourite" not in second.split("<next_stretch>")[1]  # already covered messages are not read twice
    row = store.get(conn, discussion)
    assert row["summary_upto"] > first_reach and "ZEBRA-7" in row["summary"] and "entropy" in row["summary"]


def test_a_failed_or_useless_update_keeps_the_old_summary_and_reach(conn):
    discussion = begin(conn)
    talk(conn, discussion, 20, size=500)
    meter, _ = meter_for({"summary": "Good notes about the first stretch."})
    assert summary.update(conn, meter, CONFIG, discussion, lambda: NOW)
    before = tuple(store.get(conn, discussion)[k] for k in ("summary", "summary_upto"))
    talk(conn, discussion, 14, size=500)
    for response in (LLMUnavailable("down"), {"summary": "x"}, {"other": "y"}, {"summary": 5}, ["not", "a", "dict"]):
        broken, _ = meter_for(response)
        assert summary.update(conn, broken, CONFIG, discussion, lambda: NOW) is False
        assert tuple(store.get(conn, discussion)[k] for k in ("summary", "summary_upto")) == before
    assert summary.update(conn, None, CONFIG, discussion, lambda: NOW) is False  # no model at all


def test_the_daily_budget_stops_summaries_too(conn):
    discussion = begin(conn)
    talk(conn, discussion, 20, size=500)
    conn.execute("INSERT INTO llm_usage (at, provider, model, task, cost_usd) VALUES (?, 'groq', 'm', 'assess', 5.0)", (NOW.isoformat(),))
    conn.commit()
    meter, llm = meter_for({"summary": "Should not be asked for."})
    assert summary.update(conn, meter, CONFIG, discussion, lambda: NOW) is False and llm.calls == []


def test_the_context_uses_the_summary_and_the_messages_after_it_and_not_the_covered_ones(conn):
    discussion = begin(conn)
    talk(conn, discussion, 20, size=500)
    meter, _ = meter_for({"summary": "Student corrected PIA: the ZEBRA-7 claim was wrong."})
    assert summary.update(conn, meter, CONFIG, discussion, lambda: NOW)
    store.add_message(conn, discussion, "owner", "What did I correct earlier?", NOW)
    row = store.get(conn, discussion)
    owner = store.messages(conn, discussion)[-1]
    built = context.build(conn, row, owner, DISCUSS)
    system = built.messages[0]["content"]
    assert "<earlier_conversation>" in system and "ZEBRA-7 claim was wrong" in system and built.summary_chars > 0
    sent = [m["content"] for m in built.messages[1:-2]]
    assert sent and all(int(c.split(":")[0]) >= 1 for c in sent)  # something recent is kept verbatim
    covered = [m["content"] for m in store.messages(conn, discussion) if m["id"] <= row["summary_upto"]]
    assert covered and not any(c in sent for c in covered)  # covered messages are in the summary only
    assert built.input_tokens <= DISCUSS["input_token_budget"]
    assert "<earlier_conversation>" not in context.build(conn, store.get(conn, begin(conn)), owner, DISCUSS).messages[0]["content"]


def test_the_summary_is_capped_and_a_huge_one_cannot_break_the_budget(conn):
    discussion = begin(conn)
    talk(conn, discussion, 20, size=500)
    meter, _ = meter_for({"summary": "Long notes sentence. " * 400})
    assert summary.update(conn, meter, CONFIG, discussion, lambda: NOW)
    stored = store.get(conn, discussion)["summary"]
    assert len(stored) <= DISCUSS["summary_tokens"] * 3.6 + 1
    store.add_message(conn, discussion, "owner", "Next?", NOW)
    built = context.build(conn, store.get(conn, discussion), store.messages(conn, discussion)[-1], DISCUSS)
    assert built.input_tokens <= DISCUSS["input_token_budget"]


def stretch_summariser(request):
    """A fake summariser that is cumulative: the old notes plus the first words of every message in the new stretch."""
    old = request["user"].split("<notes_so_far>\n")[1].split("\n</notes_so_far>")[0]
    stretch = request["user"].split("<next_stretch>\n")[1].split("\n</next_stretch>")[0]
    tags = re.findall(r"^(?:Student|PIA): (\d+|ZEBRA-7)", stretch, re.M)
    return {"summary": ("" if old == "(none yet)" else old + " ") + "Covered " + ", ".join(tags) + "."}


def test_sixty_messages_never_exceed_the_budget_and_the_beginning_is_still_in_reach(conn):
    discussion = begin(conn, "A very long conversation")
    meter, llm = meter_for(stretch_summariser)
    summaries = 0
    for index in range(60):
        text = ("ZEBRA-7: " if index == 0 else f"{index}: ") + "word " * 180  # about 900 characters each
        store.add_message(conn, discussion, "owner" if index % 2 == 0 else "assistant", text, NOW)
        if index % 2 == 1:  # after every reply, as the server does
            summaries += summary.update(conn, meter, CONFIG, discussion, lambda: NOW)
            store.add_message(conn, discussion, "owner", f"question {index}", NOW)
            built = context.build(conn, store.get(conn, discussion), store.messages(conn, discussion)[-1], DISCUSS)
            assert built.input_tokens <= DISCUSS["input_token_budget"], (index, built.input_tokens)
            conn.execute("DELETE FROM discussion_messages WHERE id = ?", (store.messages(conn, discussion)[-1]["id"],))
            conn.commit()
    assert summaries >= 5  # the summary advanced many times, not once
    store.add_message(conn, discussion, "owner", "What did we start with?", NOW)
    final = context.build(conn, store.get(conn, discussion), store.messages(conn, discussion)[-1], DISCUSS)
    system = final.messages[0]["content"]
    assert "ZEBRA-7" in system  # message 1 left the verbatim window long ago; the summary carries it
    assert not any("ZEBRA-7" in m["content"] for m in final.messages[1:])
    assert final.input_tokens <= DISCUSS["input_token_budget"]


def test_a_summary_update_runs_after_the_stream_closes_and_the_next_turn_uses_it(tmp_path):
    world = discussion_world(tmp_path, "A reply.", json=[{"summary": "Student prefers examples over proofs; ZEBRA-7 was discussed."}])
    discussion = start(world)
    talk(world["conn"], discussion, 20, size=500)
    response, events = say(world, discussion, "And now?")
    assert kinds(events)[-1] == "done" and "title" not in kinds(events)  # not the first exchange
    assert turn.FOLLOWUPS.wait()
    row = store.get(world["conn"], discussion)
    assert "ZEBRA-7" in row["summary"] and row["summary_upto"] > 0
    say(world, discussion, "Remind me what I prefer.")
    system = world["chat"].calls[-1]["messages"][0]["content"]
    assert "Student prefers examples" in system and len(world["json"].calls) == 1
    assert json.loads(json.dumps(world["chat"].calls[-1]["messages"]))  # the request is plain data
