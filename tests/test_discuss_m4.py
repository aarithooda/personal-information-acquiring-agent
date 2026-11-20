"""Discussions M4 (web search) and the citation support check, with no network: the Groq client against a MockTransport that replays
the real browser_search response from the M0 checks, the metered fee, the web adapter's own verification of every page, the daily
cap, and the check that each cited sentence is supported by the source it cites (a scripted model)."""

import json
import time

import httpx
import pytest

from pia.discuss import retrieve, route, store, verify
from pia.discuss.prompts import WEB_CAPPED_NOTE, WEB_FAILED_NOTE
from pia.discuss.retrieve import Retriever, web
from pia.discuss.retrieve.base import AdapterError, Context
from pia.intel.usage import Meter, ModelConfig, web_searches_today
from pia.llm.client import GroqClient, LLMBadOutput, LLMRateLimited, LLMUnavailable
from pia.store import db
from tests.discuss_helpers import PUBLIC, Duo, ScriptedWeb, Web, discussion_world, fixture, kinds, quiet_sources, say, start
from tests.platform_helpers import NOW, ScriptedChat, make_db

CURRENT = {"action": "retrieve", "needs": ["current"], "queries": ["hawking radiation evaporation open problem"], "refers_to_sources": [], "reason": "asks what is current"}
GOOD, THIN, BLOCKED, PRIVATE, ROBOTS = "good.example.org", "thin.example.org", "blocked.example.org", "intranet.example.org", "robots.example.org"
REASONING = "Need browse search.Open some.Need 5 best."  # the start of `message.reasoning` in the M0 sample: it must never reach a stored row or the page


@pytest.fixture(autouse=True)
def calm():
    quiet_sources()
    yield
    retrieve.COOLDOWNS.clear()


def page(title: str, *paragraphs: str) -> bytes:
    return f"<html><head><title>{title}</title></head><body><nav>Menu</nav><article>{''.join(f'<p>{text}</p>' for text in paragraphs)}</article></body></html>".encode()


LONG = "Hawking radiation is the thermal emission predicted for black holes, and whether it is ever observed is still unsettled in this review. "
GOOD_PAGE = page("The open problem of black hole evaporation", LONG * 2, "Nobody has detected Hawking radiation from an astrophysical black hole; searches for evaporating primordial black holes in gamma ray data have so far found no signal.", "Unrelated notes about the site and its funding, repeated for length. " * 6)


class Sites(Web):
    """The arXiv and OpenAlex fixtures plus a few websites: a good page, a thin one, a blocked one, and one whose robots.txt forbids PIA."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.pages = {GOOD: (200, GOOD_PAGE), THIN: (200, page("Thin", "Too short.")), BLOCKED: (403, b"no"), ROBOTS: (200, GOOD_PAGE)}
        self.fetched: list[str] = []

    def __call__(self, request):
        host = request.url.host
        if host == ROBOTS and request.url.path == "/robots.txt":
            return httpx.Response(200, content=b"User-agent: *\nDisallow: /")
        if host in self.pages and request.url.path != "/robots.txt":
            self.calls.append(host)
            self.fetched.append(str(request.url))
            code, body = self.pages[host]
            return httpx.Response(code, content=body, headers={"content-type": "text/html; charset=utf-8"})
        return super().__call__(request)


def pages_named(*urls: str) -> list[dict]:
    return [{"url": url, "title": f"Search title {index}"} for index, url in enumerate(urls)]


# ---------- GroqClient.web_search ----------


def groq(handler) -> tuple[GroqClient, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def record(request):
        seen.append(request)
        return handler(request)

    return GroqClient("gsk_test", httpx.Client(transport=httpx.MockTransport(record)), sleep=lambda seconds: None), seen


def sample() -> dict:
    return json.loads(fixture("groq_browser_search_response.json"))


def test_candidates_come_only_from_the_search_tools_results_never_from_the_prose():
    payload = sample()
    prose_only = "https://made-up-from-memory.example/paper"
    payload["choices"][0]["message"]["content"] += f"\n{prose_only} | A title | A summary."
    client, seen = groq(lambda request: httpx.Response(200, json=payload))
    found = client.web_search(model="openai/gpt-oss-20b", query="hawking radiation open problem")
    urls = [entry["url"] for entry in found]
    assert urls == ["https://arxiv.org/abs/2606.10013", "https://www.aanda.org/articles/aa/full_html/2026/05/aa60258-26/aa60258-26.html",
                    "https://ui.adsabs.harvard.edu/abs/2026JHEAp..5300623P/abstract", "https://arxiv.org/abs/2509.17599", "https://ar5iv.org/abs/2606.10013"]
    assert prose_only not in urls and "https://arxiv.org/abs/2408.01560" not in urls  # two of the five prose URLs in the M0 sample were in no tool result
    assert len(urls) == len(set(urls)) and all(set(entry) == {"url", "title"} for entry in found)  # de-duplicated; searches before page opens
    request = json.loads(seen[0].content)
    assert request["model"] == "openai/gpt-oss-20b" and request["tools"] == [{"type": "browser_search"}] and request["tool_choice"] == "required"
    assert request["reasoning_effort"] == "low" and "stream" not in request and "response_format" not in request and len(request["tools"]) == 1
    assert client.last_tool_calls == {"search": 1, "open": 2} and client.last_usage == {"input_tokens": 57472, "output_tokens": 611}
    assert len(seen) == 1  # never retried


def test_the_models_reasoning_never_leaves_the_client():
    client, _ = groq(lambda request: httpx.Response(200, json=sample()))
    found = client.web_search(model="m", query="q")
    assert REASONING not in json.dumps(found) and not hasattr(client, "reasoning")
    assert REASONING not in json.dumps(vars(client), default=str)


def test_an_empty_answer_is_a_failed_search_but_what_it_cost_is_still_known():
    payload = sample()
    payload["choices"][0]["message"]["content"] = ""
    client, seen = groq(lambda request: httpx.Response(200, json=payload))
    with pytest.raises(LLMBadOutput, match="without an answer"):
        client.web_search(model="m", query="q")
    assert client.last_usage["input_tokens"] == 57472 and client.last_tool_calls == {"search": 1, "open": 2} and len(seen) == 1  # the runaway M0 search: paid for, not retried


def test_a_search_that_returns_no_pages_and_one_that_is_refused_are_failures_and_not_retried():
    payload = sample()
    payload["choices"][0]["message"]["executed_tools"] = [{"name": "browser.search", "search_results": {"results": []}}]
    client, seen = groq(lambda request: httpx.Response(200, json=payload))
    with pytest.raises(LLMBadOutput, match="no pages"):
        client.web_search(model="m", query="q")
    busy, seen_busy = groq(lambda request: httpx.Response(429, json={"error": {"message": "Rate limit reached. Please try again in 47s", "code": "rate_limit_exceeded"}}))
    with pytest.raises(LLMUnavailable):
        busy.web_search(model="m", query="q")
    assert len(seen_busy) == 1 and busy.last_usage is None and busy.last_tool_calls is None


# ---------- Meter.web_search: tokens plus the tool fee ----------


def priced() -> ModelConfig:
    return ModelConfig.load()


def test_the_tool_fee_is_computed_from_the_tool_calls_and_booked_as_requests():
    config = priced()
    meter = Meter(Duo(ScriptedChat(), None, web_llm=ScriptedWeb(pages_named("https://a.example/x"), usage={"input_tokens": 57472, "output_tokens": 611}, tools={"search": 2, "open": 3})), config, clock=lambda: NOW)
    meter.web_search(model="openai/gpt-oss-20b", query="q")
    conn = make_db()
    meter.flush(conn)
    row = conn.execute("SELECT * FROM llm_usage WHERE task = 'web_search'").fetchone()
    tokens = 57472 * 0.075 / 1e6 + 611 * 0.30 / 1e6
    assert row["unit"] == "requests" and row["quantity"] == 5 and row["ok"] == 1 and row["input_tokens"] == 57472
    assert row["cost_usd"] == pytest.approx(tokens + 2 * 0.005 + 3 * 0.001)
    assert config.prices["browser_search"] == {"provider": "groq", "per_request": 0.005, "per_open": 0.001}
    assert web_searches_today(conn, NOW) == 1


def test_a_failed_search_is_recorded_with_its_cost_and_counts_toward_the_daily_cap():
    meter = Meter(Duo(ScriptedChat(), None, web_llm=ScriptedWeb(LLMBadOutput("the web search ended without an answer"))), priced(), clock=lambda: NOW)
    with pytest.raises(LLMBadOutput):
        meter.web_search(model="openai/gpt-oss-20b", query="q")
    conn = make_db()
    meter.flush(conn)
    row = conn.execute("SELECT ok, error, cost_usd, quantity FROM llm_usage").fetchone()
    assert row["ok"] == 0 and "without an answer" in row["error"] and row["quantity"] == 3 and row["cost_usd"] > 0.007
    assert web_searches_today(conn, NOW) == 1


# ---------- the web adapter verifies every page itself ----------


def make_ctx(sites: Sites, search) -> Context:
    client = httpx.Client(transport=httpx.MockTransport(sites), follow_redirects=False)
    from pia.acquire.safefetch import RobotsCache
    return Context(http=client, environ={}, now=NOW, deadline=time.monotonic() + 30, timeout=30, web_search=search, resolver=lambda host: ["10.0.0.5"] if host == PRIVATE else ["93.184.216.34"],
                   robots=RobotsCache(), max_candidates=6)


def test_only_pages_that_open_and_have_enough_text_become_sources():
    sites = Sites()
    sites.pages[PRIVATE] = (200, GOOD_PAGE)
    named = pages_named(f"https://{GOOD}/review", f"https://{THIN}/note", f"https://{BLOCKED}/paper", f"https://{PRIVATE}/secret", f"https://{ROBOTS}/closed")
    ctx = make_ctx(sites, lambda query: named)
    found = web.search(ctx, "hawking radiation evaporation open problem")
    assert [candidate.url for candidate in found] == [f"https://{GOOD}/review"]
    good = found[0]
    assert good.kind == "web" and good.venue == GOOD and good.title == "The open problem of black hole evaporation"  # the page's own title, not the search's
    assert good.verified and 400 <= len(good.excerpt) <= 1500 and "Nobody has detected Hawking radiation" in good.excerpt and "Menu" not in good.excerpt
    assert [entry["url"].split("/")[2] for entry in ctx.dropped] == [THIN, BLOCKED, PRIVATE, ROBOTS]
    assert "too little text" in ctx.dropped[0]["why"] and "403" in ctx.dropped[1]["why"] and "public address" in ctx.dropped[2]["why"] and "robots" in ctx.dropped[3]["why"]
    assert PRIVATE not in sites.calls and ROBOTS not in sites.calls  # a refused address and a disallowed page are never requested


def test_a_prose_only_url_is_never_fetched_because_it_never_becomes_a_candidate():
    sites = Sites()
    payload = sample()
    payload["choices"][0]["message"]["content"] += f"\nhttps://{GOOD}/from-memory | t | s"
    client, _ = groq(lambda request: httpx.Response(200, json=payload))
    ctx = make_ctx(sites, lambda query: client.web_search(model="m", query=query))
    with pytest.raises(AdapterError):  # none of the pages the tool really named is one of the test sites
        web.search(ctx, "hawking radiation")
    assert GOOD not in sites.calls and sites.fetched == []


def test_a_search_whose_pages_all_fail_is_a_failed_search_and_its_usage_row_is_marked():
    sites = Sites()
    meter = Meter(Duo(ScriptedChat(), None, web_llm=ScriptedWeb(pages_named(f"https://{THIN}/a", f"https://{BLOCKED}/b"))), priced(), clock=lambda: NOW)
    ctx = make_ctx(sites, lambda query: meter.web_search(model="m", query=query))
    ctx.mark_failed = lambda why: meter.mark_failed("web_search", why)
    with pytest.raises(AdapterError, match="none could be opened"):
        web.search(ctx, "q")
    assert meter.records[0].ok is False and "could be opened" in meter.records[0].error


def test_the_excerpt_is_the_stretch_that_matches_the_question_best():
    text = "\n\n".join(["Filler about the history of the site. " * 8, "Quantum tunnelling through the horizon was proposed in 2000. " * 3, "More filler about unrelated matters entirely. " * 8])
    excerpt = web.best_excerpt(text, "tunnelling horizon", limit=300)
    assert "tunnelling" in excerpt and len(excerpt) <= 300 and "history of the site" not in excerpt


def test_a_short_closing_paragraph_that_mentions_the_words_does_not_make_the_excerpt_a_single_sentence():
    text = "\n\n".join(["Opening background paragraph about the subject at length. " * 8, "Tunnelling horizon is mentioned in this short closing remark only."])
    excerpt = web.best_excerpt(text, "tunnelling horizon")
    assert len(excerpt) >= 400 and excerpt.startswith("Opening background")


# ---------- the retriever: the daily cap, failures, no retries ----------


def run_retriever(tmp_path, search, sites=None, *, config=None, seed_today=0, queries=("hawking radiation open problem",)):
    conn = make_db()
    for _ in range(seed_today):
        conn.execute("INSERT INTO llm_usage (at, provider, model, task, unit, quantity) VALUES (?, 'groq', 'm', 'web_search', 'requests', 3)", (db.iso(NOW),))
    conn.commit()
    sites = sites or Sites()
    client = httpx.Client(transport=httpx.MockTransport(sites))
    config = config or ModelConfig.load()
    retriever = Retriever(client, config, environ={}, root=tmp_path, resolver=PUBLIC)
    meter = Meter(Duo(ScriptedChat(), None, web_llm=search), config, clock=lambda: NOW)
    result = retriever.run(conn, needs=["current"], queries=list(queries), existing=[], now=NOW, meter=meter)
    meter.flush(conn)
    return result, conn, sites


def web_entry(result):
    return next(entry for entry in result.searched if entry["adapter"] == "web")


def test_a_current_question_searches_the_web_and_keeps_only_pages_it_could_read(tmp_path):
    search = ScriptedWeb(pages_named(f"https://{GOOD}/review", f"https://{THIN}/note"))
    result, conn, _ = run_retriever(tmp_path, search)
    assert "web" in result.adapters and len(search.calls) == 1 and search.calls[0]["model"] == "openai/gpt-oss-20b"
    assert [c.url for c in result.new if c.adapter == "web"] == [f"https://{GOOD}/review"]
    entry = web_entry(result)
    assert entry["count"] == 1 and "error" not in entry and entry["dropped"][0]["url"].endswith("/note")
    assert conn.execute("SELECT COUNT(*) FROM llm_usage WHERE task = 'web_search' AND ok = 1").fetchone()[0] == 1


def test_at_the_daily_cap_the_web_is_skipped_and_the_search_line_says_so(tmp_path):
    search = ScriptedWeb(pages_named(f"https://{GOOD}/review"))
    config = ModelConfig.load()
    cap = config.discuss["web_searches_per_day"]
    assert cap == 10
    result, conn, sites = run_retriever(tmp_path, search, config=config, seed_today=cap)
    assert search.calls == [] and GOOD not in sites.calls  # no model call and no page fetch
    entry = web_entry(result)
    assert entry["capped"] is True and entry["count"] == 0 and "could not be checked today" in entry["error"] and "10 web searches a day" in entry["error"]
    assert conn.execute("SELECT COUNT(*) FROM llm_usage WHERE task = 'web_search'").fetchone()[0] == cap  # the skip is not itself a search
    assert {"arxiv", "openalex"} <= {e["adapter"] for e in result.searched}  # the other sources still ran


def test_one_search_below_the_cap_still_runs_and_a_lowered_cap_applies(tmp_path):
    config = ModelConfig.load()
    config.discuss["web_searches_per_day"] = 2
    search = ScriptedWeb(pages_named(f"https://{GOOD}/review"))
    result, _, _ = run_retriever(tmp_path, search, config=config, seed_today=1)
    assert len(search.calls) == 1 and web_entry(result)["count"] == 1
    again = ScriptedWeb(pages_named(f"https://{GOOD}/review"))
    capped, _, _ = run_retriever(tmp_path, again, config=config, seed_today=2)
    assert again.calls == [] and web_entry(capped)["capped"] is True


@pytest.mark.parametrize("failure", [LLMBadOutput("the web search ended without an answer"), LLMBadOutput("the web search returned no pages"), LLMUnavailable("Groq request failed: HTTP 500"),
                                      LLMRateLimited("Groq's rate limit is reached.", retry_after=47)])
def test_an_empty_failed_or_rate_limited_search_is_recorded_and_never_retried(tmp_path, failure):
    search = ScriptedWeb(failure)
    result, conn, sites = run_retriever(tmp_path, search)
    assert len(search.calls) == 1  # one attempt, whatever happened
    entry = web_entry(result)
    assert entry["count"] == 0 and entry["error"] and "capped" not in entry and not sites.fetched
    row = conn.execute("SELECT ok, error, unit FROM llm_usage WHERE task = 'web_search'").fetchone()
    assert row["ok"] == 0 and row["unit"] == "requests" and row["error"]
    assert web_searches_today(conn, NOW) == 1  # a failed search still counts toward the day's limit


def test_the_other_sources_carry_on_when_the_web_fails(tmp_path):
    result, _, _ = run_retriever(tmp_path, ScriptedWeb(LLMUnavailable("down")))
    assert len([c for c in result.new if c.adapter in ("arxiv", "openalex")]) > 0 and result.errors == 1


def test_the_web_is_off_when_the_registry_says_so_and_for_questions_that_are_not_about_the_present(tmp_path):
    config = ModelConfig.load()
    config.discuss["sources"]["web"] = {"enabled": False}
    search = ScriptedWeb(pages_named(f"https://{GOOD}/review"))
    result, _, _ = run_retriever(tmp_path, search, config=config)
    assert search.calls == [] and "web" not in result.adapters
    conn = make_db()
    client = httpx.Client(transport=httpx.MockTransport(Sites()))
    plain = Retriever(client, ModelConfig.load(), environ={}, root=tmp_path, resolver=PUBLIC)
    assert "web" not in [spec.name for spec in plain.plan(["papers"])] and "web" in [spec.name for spec in plain.plan(["current"])]
    assert conn is not None


# ---------- the router's `current` path ----------


@pytest.mark.parametrize("text", ["is this still an open problem?", "What is the latest on this?", "Has anyone since proved it?", "Is this still true today?",
                                  "what do people believe nowadays about information loss", "Any progress on this lately?",
                                  "Is it still being debated, or has it been settled?", "Has the conjecture been proved yet?"])
def test_questions_about_what_is_current_force_a_search_with_the_current_need(text):
    assert route.forced_decision(text) == "retrieve" and route.CURRENT_WORDS.search(text)


def test_current_words_do_not_fire_on_ordinary_questions():
    assert route.CURRENT_WORDS.search("what are the latest results") and not route.CURRENT_WORDS.search("explain the horizon")
    assert route.forced_decision("why does the horizon radiate?") == "" and not route.CURRENT_WORDS.search("Who proved it in 1975, and how?")


# ---------- a whole turn ----------


def read_row(world, discussion, column="retrieval"):
    row = world["conn"].execute(f"SELECT {column} FROM discussion_messages WHERE discussion_id = ? AND role = 'assistant' ORDER BY id DESC LIMIT 1", (discussion,)).fetchone()
    return json.loads(row[0]) if column == "retrieval" else row[0]


def web_world(tmp_path, *scripts, search=None, verify_script=None, route_script=None, config=None):
    sites = Sites()
    search = search or ScriptedWeb(pages_named(f"https://{GOOD}/review", f"https://{THIN}/note"))
    world = discussion_world(tmp_path, *scripts, route=route_script or [CURRENT], web=sites, search=search, verify=verify_script, config=config)
    world["sites"] = sites
    return world


def test_a_current_question_searches_the_web_cites_a_page_that_opens_and_labels_it_by_its_site(tmp_path):
    world = web_world(tmp_path, "Nobody has detected the radiation from a real black hole yet [3].")
    discussion = start(world)
    response, events = say(world, discussion, "is this still an open problem?")
    assert response.status_code == 200
    statuses = [data for name, data in events if name == "status"]
    assert statuses[0]["stage"] == "searching" and "the web" in statuses[0]["detail"] and "up to a minute" in statuses[0]["detail"]
    sources = dict(events)["sources"]
    web_source = next(s for s in sources["sources"] if s["kind"] == "web")
    assert web_source["venue"] == GOOD and web_source["url"] == f"https://{GOOD}/review" and web_source["title"] == "The open problem of black hole evaporation"
    assert not any(THIN in s["url"] for s in sources["sources"])
    entry = next(e for e in sources["searched"] if e["adapter"] == "web")
    assert entry["count"] == 1 and entry["dropped"][0]["why"] == "too little text to rely on"
    system = world["chat"].calls[0]["messages"][0]["content"]
    assert f"https://{GOOD}/review" in system and "Nobody has detected Hawking radiation" in system
    saved = read_row(world, discussion)
    assert saved["route"]["needs"] == ["current"] and saved["searched"][-1]["adapter"] in {"web", "openalex", "arxiv"}
    usage = world["conn"].execute("SELECT task, ok, unit, quantity FROM llm_usage WHERE task = 'web_search'").fetchall()
    assert [tuple(row) for row in usage] == [("web_search", 1, "requests", 3.0)]


def test_at_the_cap_the_reply_and_the_search_line_say_the_web_could_not_be_checked_today(tmp_path):
    config = ModelConfig.load()
    config.discuss["web_searches_per_day"] = 1
    world = web_world(tmp_path, "I could not check the web today, so this may be out of date.", config=config)
    world["conn"].execute("INSERT INTO llm_usage (at, provider, model, task, unit, quantity) VALUES (?, 'groq', 'm', 'web_search', 'requests', 3)", (db.iso(NOW),))
    world["conn"].commit()
    discussion = start(world)
    response, events = say(world, discussion, "what is the latest on this?")
    sources = dict(events)["sources"]
    entry = next(e for e in sources["searched"] if e["adapter"] == "web")
    assert entry["capped"] is True and "could not be checked today" in entry["error"]
    assert world["search"].calls == []
    assert WEB_CAPPED_NOTE in world["chat"].calls[0]["messages"][0]["content"]
    assert dict(events)["done"]["message"]["searched"] == sources["searched"]


def test_a_failed_web_search_tells_the_model_it_could_not_check_and_nothing_is_retried(tmp_path):
    world = web_world(tmp_path, "The web search did not work, so I cannot say what is current.", search=ScriptedWeb(LLMBadOutput("the web search ended without an answer")))
    discussion = start(world)
    say(world, discussion, "is this still an open problem?")
    assert len(world["search"].calls) == 1 and WEB_FAILED_NOTE in world["chat"].calls[0]["messages"][0]["content"]
    assert world["conn"].execute("SELECT ok FROM llm_usage WHERE task = 'web_search'").fetchone()[0] == 0


def test_the_models_reasoning_text_is_never_stored_or_sent_to_the_page(tmp_path):
    payload = sample()
    client = GroqClient("gsk_test", httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=payload))))
    search = ScriptedWeb()
    search.web_search = lambda **kwargs: client.web_search(**kwargs) and pages_named(f"https://{GOOD}/review")
    world = web_world(tmp_path, "A reply.", search=search)
    discussion = start(world)
    response, events = say(world, discussion, "is this still an open problem?")
    everything = response.text + json.dumps([dict(row) for row in world["conn"].execute("SELECT * FROM discussion_messages")]) + json.dumps([dict(row) for row in world["conn"].execute("SELECT * FROM llm_usage")])
    assert REASONING not in everything and "reasoning" not in everything.lower().replace("reasoning_effort", "")


# ---------- the citation support check ----------


def verdicts(*triples):
    return {"results": [{"claim": claim, "source": source, "verdict": verdict} for claim, source, verdict in triples]}


def checked_world(tmp_path, reply, answer, **options):
    return discussion_world(tmp_path, reply, route=[{"action": "retrieve", "needs": ["papers"], "queries": ["hawking radiation"], "refers_to_sources": [], "reason": "papers"}],
                            web=Web(), verify=[answer], **options)


REPLY = "Hawking derived the effect [1]. A made-up claim about trucks [2]. A weaker echo [3]. Both together [1, 2]."


def test_an_unsupported_marker_is_removed_a_partial_one_is_flagged_and_the_check_is_recorded(tmp_path):
    world = checked_world(tmp_path, REPLY, verdicts((1, 1, "supported"), (2, 2, "unsupported"), (3, 3, "partial"), (4, 1, "supported"), (4, 2, "unsupported")))
    discussion = start(world)
    response, events = say(world, discussion, "find me the original papers on this")
    assert "Checking citations…" in [d["detail"] for n, d in events if n == "status" and d["stage"] == "checking"]
    done = dict(events)["done"]["message"]
    assert done["content"] == "Hawking derived the effect [1]. A made-up claim about trucks. A weaker echo [3]. Both together [1]."
    assert done["cited"] == [1, 3] and done["verification"] == {"checked": True, "partial": [[1, 3]], "unchecked": [], "removed": 2}
    stored = read_row(world, discussion)["verification"]
    assert stored["checked"] is True and stored["unsupported"] == 2 and stored["partial"] == 1 and stored["pairs"] == 5 and stored["partial_markers"] == [[1, 3]]
    assert [item["source"] for item in stored["removed"]] == [2, 2] and "trucks" in stored["removed"][0]["claim"]
    assert read_row(world, discussion, "content") == done["content"]  # what is saved is what was checked
    cited = [row[0] for row in world["conn"].execute("SELECT s.ordinal FROM message_citations c JOIN discussion_sources s ON s.id = c.source_id ORDER BY 1")]
    assert cited == [1, 3]
    assert detail_of(world, discussion)["messages"][-1]["verification"]["partial"] == [[1, 3]]
    row = world["conn"].execute("SELECT model, ok, input_tokens FROM llm_usage WHERE task = 'discuss_verify'").fetchone()
    assert row["model"] == "openai/gpt-oss-120b" and row["ok"] == 1 and row["input_tokens"] > 0  # metered like any call, so it counts toward the daily budget
    request = world["verify"].calls[0]
    assert request["retries"] == 0 and request["schema_name"] == "citation_check" and "<source_text>" in request["user"]


def detail_of(world, discussion):
    return world["client"].get(f"/api/discussions/{discussion}").json()


def test_the_check_sees_each_claim_with_the_text_of_only_the_sources_it_cites(tmp_path):
    world = checked_world(tmp_path, "Alpha claim [1]. Beta claim [2, 3].", verdicts((1, 1, "supported"), (2, 2, "supported"), (2, 3, "supported")))
    discussion = start(world)
    say(world, discussion, "find me the original papers on this")
    user = world["verify"].calls[0]["user"]
    assert "1. Alpha claim. (cites 1)" in user and "2. Beta claim. (cites 2, 3)" in user and "claim 2, source 3" in user and "[4]" not in user
    assert "Using the Damour-Ruffini-Sannan" in user  # a source's own text, which is what a claim must rest on


def test_a_failed_or_rate_limited_check_keeps_the_citations_marked_not_checked(tmp_path):
    world = checked_world(tmp_path, "Hawking derived the effect [1].", LLMRateLimited("Groq's rate limit is reached.", retry_after=40))
    discussion = start(world)
    response, events = say(world, discussion, "find me the original papers on this")
    done = dict(events)["done"]["message"]
    assert done["content"] == "Hawking derived the effect [1]." and done["cited"] == [1]
    assert done["verification"] == {"checked": False, "partial": [], "unchecked": [], "removed": 0}
    stored = read_row(world, discussion)["verification"]
    assert stored["checked"] is False and stored["reason"] == "failed" and len(world["verify"].calls) == 1  # never retried
    assert world["conn"].execute("SELECT ok FROM llm_usage WHERE task = 'discuss_verify'").fetchone()[0] == 0


def test_a_pair_the_model_left_out_is_not_treated_as_verified(tmp_path):
    world = checked_world(tmp_path, "One [1]. Two [2].", verdicts((1, 1, "supported")))
    discussion = start(world)
    _, events = say(world, discussion, "find me the original papers on this")
    done = dict(events)["done"]["message"]
    assert done["content"] == "One [1]. Two [2]." and done["verification"]["checked"] is False and done["verification"]["unchecked"] == [[1, 2]]


def test_nothing_cited_means_no_check_and_no_call(tmp_path):
    world = checked_world(tmp_path, "A reply with no citation markers at all.", verdicts())
    discussion = start(world)
    _, events = say(world, discussion, "find me the original papers on this")
    assert world["verify"].calls == [] and dict(events)["done"]["message"]["verification"] is None
    assert "verification" not in read_row(world, discussion) and not any(d.get("stage") == "checking" for n, d in events if n == "status")
    assert world["conn"].execute("SELECT COUNT(*) FROM llm_usage WHERE task = 'discuss_verify'").fetchone()[0] == 0


def test_the_check_can_be_switched_off(tmp_path):
    config = ModelConfig.load()
    config.discuss["verify_citations"] = False
    world = checked_world(tmp_path, "Hawking derived the effect [1].", verdicts((1, 1, "unsupported")), config=config)
    discussion = start(world)
    _, events = say(world, discussion, "find me the original papers on this")
    assert world["verify"].calls == [] and dict(events)["done"]["message"]["content"] == "Hawking derived the effect [1]."


def test_a_stopped_reply_keeps_its_citations_marked_not_checked(tmp_path):
    outcome = verify.not_checked("stopped", [1], "Text [1].")
    assert outcome.text == "Text [1]." and outcome.verification == {"checked": False, "reason": "stopped"}


def test_markers_are_numbered_the_way_the_page_numbers_them_and_a_marker_after_the_full_stop_belongs_to_that_sentence(tmp_path):
    conn = make_db()
    discussion = _discussion_with_sources(conn, 3)
    meter = Meter(Duo(ScriptedChat(), None, verify_llm=_Script(verdicts((1, 1, "partial"), (2, 2, "supported"), (2, 3, "unsupported")))), ModelConfig.load(), clock=lambda: NOW)
    text = "First claim. [1]\n\nSecond claim [2, 3]."
    checked = verify.check(conn, meter, ModelConfig.load(), discussion, text, [1, 2, 3])
    assert checked.text == "First claim. [1]\n\nSecond claim [2]." and checked.cited == [1, 2]
    assert checked.verification["partial_markers"] == [[0, 1]] and checked.verification["removed"][0]["source"] == 3


class _Script:
    def __init__(self, answer):
        self.answer, self.last_usage, self.calls = answer, {"input_tokens": 400, "output_tokens": 30}, []

    def complete_json(self, **kwargs):
        self.calls.append(kwargs)
        return self.answer


def _discussion_with_sources(conn, count):
    from pia.discuss.anchor import Anchor
    from pia.discuss.retrieve.base import Candidate
    from tests.platform_helpers import add_item

    discussion = store.create(conn, Anchor.from_item(conn, add_item(conn, "An article", content="Text of the article.")), NOW)
    store.add_sources(conn, discussion, [Candidate(kind="web", url=f"https://s{n}.example.org/p", title=f"Source {n}", excerpt=f"Text of source {n}.") for n in range(1, count + 1)], None, NOW)
    return discussion
