"""Discussions retrieval (M3): every adapter against fixtures (good, empty, malformed, 429, timeout), the source registry,
merging and ranking, and the router. No network: every HTTP call is answered by an httpx.MockTransport."""

import json
import time
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from pia.discuss import privacy, retrieve, route, store
from pia.discuss.anchor import Anchor
from pia.discuss.retrieve import Retriever, arxiv, library, openalex, semantic_scholar, wikipedia
from pia.discuss.retrieve.base import AdapterError, Candidate, Context, RateLimited, arxiv_id_from, doi_from, keywords
from pia.intel.usage import Meter, ModelConfig
from pia.llm.client import LLMRateLimited, LLMUnavailable
from tests.discuss_helpers import Web, fixture, quiet_sources
from tests.platform_helpers import NOW, ScriptedChat, ScriptedLLM, add_item, add_source, make_db

@pytest.fixture(autouse=True)
def calm():
    quiet_sources()
    yield
    retrieve.COOLDOWNS.clear()


def make_ctx(handler, *, key=None, timeout=8.0, budget=8.0) -> Context:
    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    return Context(http=client, environ={}, now=NOW, deadline=time.monotonic() + budget, timeout=timeout, key=key)


def answer(content: bytes, status=200, headers=None):
    return lambda request: httpx.Response(status, content=content, headers=headers or {})


def boom(request):
    raise httpx.ReadTimeout("slow", request=request)


# ---------- query words ----------


def test_keywords_keep_the_topic_and_drop_filler_and_the_words_of_the_request():
    assert keywords("find me the original papers on Hawking radiation") == ["hawking", "radiation"]
    assert keywords("The Schwarzschild metric, and the Schwarzschild radius") == ["schwarzschild", "metric", "radius"]
    assert keywords("what is it") == []
    assert arxiv_id_from("https://arxiv.org/abs/2301.12345v2") == "2301.12345" and arxiv_id_from("http://arxiv.org/pdf/hep-th/9907001v3") == "hep-th/9907001"
    assert arxiv_id_from("10.48550/arXiv.2301.12345") == "2301.12345" and arxiv_id_from("https://example.com/x") == ""
    assert doi_from("https://doi.org/10.1103/PhysRevLett.85.5042") == "10.1103/physrevlett.85.5042" and doi_from("not a doi") == ""


# ---------- arXiv ----------


def test_arxiv_queries_require_every_word_or_one_quoted_phrase():
    assert arxiv.build_query("Hawking radiation") == "all:hawking AND all:radiation"
    assert arxiv.build_query("find me the original papers on Hawking radiation entropy") == "all:hawking AND all:radiation AND all:entropy"
    assert arxiv.build_query('"black hole" information paradox') == 'all:"black hole"'
    assert arxiv.build_query("a b c d e f g quantum gravity loop spin foam amplitudes extra words") .count(" AND ") == arxiv.MAX_TERMS - 1  # never an over-constrained query
    with pytest.raises(AdapterError):
        arxiv.build_query("the of and")


def test_arxiv_good_response_is_parsed_over_https_with_an_and_query():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, content=fixture("arxiv_atom.xml"))

    found = arxiv.search(make_ctx(handler), "original papers on Hawking radiation")
    request = seen[0]
    assert request.url.scheme == "https" and request.url.host == "export.arxiv.org"
    assert request.url.params["search_query"] == "all:hawking AND all:radiation" and request.url.params["max_results"] == "5"
    assert len(found) == 2 and found[1].arxiv_id == "2202.03731"
    first = found[0]
    assert first.kind == "arxiv" and first.url == "https://arxiv.org/abs/0910.1198" and first.arxiv_id == "0910.1198"
    assert first.title == "Hawking Radiation of Linear Dilaton Black Holes in Various Theories" and first.published == "2009-10-07"
    assert first.doi == "10.1007/s10773-009-0156-1" and first.venue.startswith("Int.J.Theor.Phys") and "Using the Damour-Ruffini" in first.excerpt
    assert "  " not in first.excerpt and first.authors


def test_arxiv_empty_feed_is_no_results_not_an_error():
    empty = b"""<?xml version='1.0' encoding='UTF-8'?><feed xmlns='http://www.w3.org/2005/Atom'><id>x</id><title>q</title><updated>2026-01-01T00:00:00Z</updated></feed>"""
    assert arxiv.search(make_ctx(answer(empty)), "hawking radiation") == []


def test_arxiv_malformed_answers_are_adapter_errors():
    with pytest.raises(AdapterError, match="could not read"):
        arxiv.search(make_ctx(answer(b"<html><body>Service unavailable</body>")), "hawking radiation")
    with pytest.raises(AdapterError, match="could not read"):
        arxiv.search(make_ctx(answer(b"")), "hawking radiation")
    no_id = b"""<?xml version='1.0'?><feed xmlns='http://www.w3.org/2005/Atom'><id>x</id><title>q</title><updated>2026-01-01T00:00:00Z</updated>
        <entry><id>not-an-arxiv-id</id><title>Odd</title></entry></feed>"""
    assert arxiv.search(make_ctx(answer(no_id)), "hawking radiation") == []  # an entry that cannot be identified is not a citable source


def test_arxiv_429_and_timeouts_are_reported_not_raised_as_crashes():
    with pytest.raises(RateLimited) as info:
        arxiv.search(make_ctx(answer(b"slow down", 429, {"Retry-After": "7"})), "hawking radiation")
    assert info.value.retry_after == 7
    with pytest.raises(AdapterError, match="in time"):
        arxiv.search(make_ctx(boom), "hawking radiation")
    with pytest.raises(AdapterError, match="HTTP 500"):
        arxiv.search(make_ctx(answer(b"", 500)), "hawking radiation")


def test_arxiv_requests_are_spaced_three_seconds_apart_and_give_up_rather_than_overrun_a_deadline():
    now = [100.0]
    slept = []
    throttle = arxiv.Throttle(3.0, clock=lambda: now[0], sleep=lambda seconds: (slept.append(seconds), now.__setitem__(0, now[0] + seconds)))
    throttle.wait(deadline=now[0] + 8)
    assert slept == []                      # the first request goes straight away
    throttle.wait(deadline=now[0] + 8)
    assert slept == [3.0]                   # the second waits out the gap
    now[0] += 0.5
    with pytest.raises(AdapterError):       # a third would have to wait 2.5 s: beyond a 1 s deadline, so it declines instead
        throttle.wait(deadline=now[0] + 1)


# ---------- OpenAlex ----------


def test_openalex_good_response_gives_papers_with_abstracts_rebuilt_from_the_inverted_index():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, content=fixture("openalex_works.json"))

    found = openalex.search(make_ctx(handler), "Hawking radiation")
    params = seen[0].url.params
    assert seen[0].url.host == "api.openalex.org" and params["search"] == "Hawking radiation" and "abstract_inverted_index" in params["select"] and "api_key" not in params
    assert len(found) == 2
    work = next(c for c in found if c.title == "Hawking Radiation As Tunneling")
    assert work.url == "https://doi.org/10.1103/physrevlett.85.5042" and work.doi == "10.1103/physrevlett.85.5042" and work.published == "2000"
    assert work.authors == "Maulik Parikh, Frank A. Wilczek" and work.excerpt and "tunneling" in work.excerpt.lower() and "  " not in work.excerpt
    assert openalex.abstract_from({"A": [0, 3], "short": [1], "abstract": [2]}) == "A short abstract A"
    assert openalex.abstract_from(None) == "" and openalex.abstract_from({"x": "not a list"}) == ""


def test_openalex_sends_the_key_only_when_there_is_one():
    seen = []

    def handler(request):
        seen.append(request.url.params)
        return httpx.Response(200, content=fixture("openalex_works.json"))

    openalex.search(make_ctx(handler, key="k-123"), "hawking")
    assert seen[0]["api_key"] == "k-123"


def test_openalex_empty_malformed_429_and_timeout():
    assert openalex.search(make_ctx(answer(b'{"meta": {"count": 0}, "results": []}')), "nothing") == []
    for body in (b"<html>", b'{"results": "nope"}', b"[1, 2]"):
        with pytest.raises(AdapterError, match="could not read"):
            openalex.search(make_ctx(answer(body)), "x")
    with pytest.raises(RateLimited) as info:
        openalex.search(make_ctx(answer(fixture("openalex_429.json"), 429)), "hawking")
    assert info.value.retry_after == 31  # the wait comes from `retryAfter` in the body
    with pytest.raises(AdapterError, match="in time"):
        openalex.search(make_ctx(boom), "x")
    odd = b'{"results": [{"title": null}, "text", {"title": "No link", "doi": null, "primary_location": null, "id": "not a url"}]}'
    assert openalex.search(make_ctx(answer(odd)), "x") == []  # nothing here can be cited or opened
    nodoi = (b'{"results": [{"title": "Pdf only", "doi": null, "id": "https://openalex.org/W1", "primary_location": {"landing_page_url": "https://repo.example.org/files/a.pdf"}},'
             b' {"title": "Page", "doi": null, "id": "https://openalex.org/W2", "primary_location": {"landing_page_url": "https://repo.example.org/item/2"}}]}')
    assert [c.url for c in openalex.search(make_ctx(answer(nodoi)), "x", limit=5)] == ["https://openalex.org/W1", "https://repo.example.org/item/2"]  # no bare PDF addresses


# ---------- Semantic Scholar ----------


def test_semantic_scholar_good_empty_malformed_429_and_timeout():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, content=fixture("semanticscholar_search.json"))

    found = semantic_scholar.search(make_ctx(handler, key="s2-key"), "hawking tunneling")
    assert seen[0].headers["x-api-key"] == "s2-key" and seen[0].url.params["fields"].startswith("title,authors")
    assert [c.title for c in found] == ["Hawking Radiation As Tunneling", "A paper with no abstract and no identifiers"]
    assert found[0].doi == "10.1103/physrevlett.85.5042" and found[0].arxiv_id == "hep-th/9907001" and found[0].url.startswith("https://doi.org/")
    assert found[1].excerpt == "" and found[1].published == ""
    assert semantic_scholar.search(make_ctx(answer(b'{"total": 0, "offset": 0}')), "x") == []
    with pytest.raises(AdapterError, match="could not read"):
        semantic_scholar.search(make_ctx(answer(b'{"data": "x"}')), "x")
    with pytest.raises(RateLimited):
        semantic_scholar.search(make_ctx(answer(fixture("semanticscholar_429.json"), 429)), "x")
    with pytest.raises(AdapterError, match="in time"):
        semantic_scholar.search(make_ctx(boom), "x")


# ---------- Wikipedia ----------


def wiki_handler(request):
    if "/search/page" in request.url.path:
        return httpx.Response(200, content=fixture("wikipedia_search.json"))
    return httpx.Response(200, content=fixture("wikipedia_summary.json"))


def test_wikipedia_good_empty_malformed_429_403_and_timeout_and_no_identity_headers():
    seen = []

    def handler(request):
        seen.append(request)
        return wiki_handler(request)

    found = wikipedia.search(make_ctx(handler), "Hawking radiation")
    assert found and found[0].kind == "wikipedia" and found[0].url.startswith("https://en.wikipedia.org/") and found[0].excerpt
    assert all(set(request.headers) <= {"host", "accept", "accept-encoding", "connection", "user-agent"} for request in seen)  # nothing identifying is added
    assert wikipedia.search(make_ctx(answer(b'{"pages": []}')), "x") == []
    with pytest.raises(AdapterError, match="could not read"):
        wikipedia.search(make_ctx(answer(b'{"pages": 3}')), "x")
    with pytest.raises(AdapterError, match="refused"):
        wikipedia.search(make_ctx(answer(b"Please identify yourself", 403)), "x")  # M0 finding 17: the generic User-Agent is refused
    with pytest.raises(RateLimited):
        wikipedia.search(make_ctx(answer(b"", 429)), "x")
    with pytest.raises(AdapterError, match="in time"):
        wikipedia.search(make_ctx(boom), "x")


# ---------- library ----------


def test_library_search_excludes_dismissed_items_and_the_discussions_own_anchor_and_falls_back_to_any_word():
    conn = make_db()
    source = add_source(conn, "AI Lab", domains=("ai",))
    anchor = add_item(conn, "Black holes are not quite black", source=source, content="Hawking radiation and entropy")
    kept = add_item(conn, "Hawking radiation explained", source=source, content="A clear introduction to Hawking radiation.")
    gone = add_item(conn, "Hawking radiation dismissed", source=source, content="Also about Hawking radiation.")
    other = add_item(conn, "Entropy of a thermos", source=source, content="Thermodynamics of a vacuum flask.")
    conn.execute("UPDATE items SET dismissed_at = ? WHERE id = ?", ("2026-11-01T00:00:00Z", gone))
    conn.commit()
    found = library.search(conn, "Hawking radiation", exclude_item=anchor)
    assert [c.item_id for c in found] == [kept] and found[0].kind == "library" and found[0].venue == "AI Lab" and found[0].excerpt
    assert {c.item_id for c in library.search(conn, "hawking entropy", exclude_item=anchor)} == {kept, other}  # no item has both words: any-word fallback
    assert library.search(conn, "the of", exclude_item=anchor) == [] and library.search(conn, 'zzzz "quoted" OR NEAR(x)') == []


# ---------- the registry ----------


def retriever(web, *, environ=None, config=None, tmp="no-env-files") -> Retriever:
    client = httpx.Client(transport=httpx.MockTransport(web))
    return Retriever(client, config or ModelConfig.load(), environ=environ or {}, root=Path(tmp))


def test_the_registry_reads_config_wikipedia_is_off_and_semantic_scholar_needs_its_key():
    web = Web()
    plain = retriever(web)
    assert [spec.name for spec in plain.plan(["papers"])] == ["library", "arxiv", "openalex"]
    assert [spec.name for spec in plain.plan(["background"])] == ["library"]          # wikipedia is off by default
    assert [spec.name for spec in plain.plan(["library"])] == ["library"]
    keyed = retriever(web, environ={"S2_API_KEY": "key"})
    assert [spec.name for spec in keyed.plan(["papers"])] == ["library", "arxiv", "openalex", "semantic_scholar"]
    config = ModelConfig.load()
    config.discuss["sources"] = {**config.discuss["sources"], "arxiv": {"enabled": False}, "wikipedia": {"enabled": True}}
    switched = retriever(web, config=config)
    assert [spec.name for spec in switched.plan(["papers", "background"])] == ["library", "openalex", "wikipedia"]
    config.discuss["sources"] = {}
    assert [spec.name for spec in retriever(web, config=config).plan(["papers"])] == ["library", "arxiv", "openalex"]  # registry defaults when config is silent


def test_disabled_adapters_are_never_called():
    conn = make_db()
    web = Web()
    result = retriever(web).run(conn, needs=["papers", "background"], queries=["hawking radiation"], existing=[], now=NOW)
    assert set(web.calls) == {"export.arxiv.org", "api.openalex.org"}  # not Semantic Scholar (no key) and not Wikipedia (off)
    assert {entry["adapter"] for entry in result.searched} == {"library", "arxiv", "openalex"}


def test_semantic_scholar_is_called_once_per_turn_when_its_key_is_set():
    conn = make_db()
    web = Web()
    retriever(web, environ={"S2_API_KEY": "key"}).run(conn, needs=["papers"], queries=["hawking tunneling", "black hole entropy"], existing=[], now=NOW)
    assert web.calls.count("api.semanticscholar.org") == 1 and web.calls.count("export.arxiv.org") == 2  # arXiv and OpenAlex may take two queries, S2 one


def test_the_library_is_searched_on_the_turns_own_connection_and_needs_no_network():
    conn = make_db()
    source = add_source(conn, "AI Lab", domains=("ai",))
    add_item(conn, "Hawking radiation explained", source=source, content="A clear introduction to Hawking radiation.")
    web = Web()
    result = retriever(web).run(conn, needs=["library"], queries=["hawking radiation"], existing=[], now=NOW)
    assert web.calls == [] and [c.kind for c in result.new] == ["library"] and result.searched == [{"adapter": "library", "query": "hawking radiation", "count": 1}]


# ---------- one adapter failing, 429 pauses, timeouts ----------


def test_one_adapter_failing_does_not_fail_retrieval_and_is_reported_in_plain_words():
    conn = make_db()
    web = Web(status={"export.arxiv.org": (500, b"down")})
    result = retriever(web).run(conn, needs=["papers"], queries=["hawking radiation"], existing=[], now=NOW)
    assert result.new and all(c.adapter == "openalex" for c in result.new)
    failed = next(entry for entry in result.searched if entry["adapter"] == "arxiv")
    assert failed["count"] == 0 and "error" in failed["error"] and "HTTP 500" in failed["error"] and "http" not in failed["error"].lower().replace("http 500", "")
    assert result.errors == 1


def test_an_adapter_that_raises_something_unexpected_is_contained(monkeypatch):
    conn = make_db()
    monkeypatch.setattr(openalex, "search", lambda ctx, query, limit=5: 1 / 0)
    result = retriever(Web()).run(conn, needs=["papers"], queries=["hawking radiation"], existing=[], now=NOW)
    assert any(entry["adapter"] == "openalex" and entry["error"] == "could not be searched" for entry in result.searched) and result.new


def test_a_429_skips_the_adapter_this_turn_honours_retry_after_and_does_not_retry_inside_the_turn():
    conn = make_db()
    web = Web(status={"api.openalex.org": (429, fixture("openalex_429.json"))})
    first = retriever(web).run(conn, needs=["papers"], queries=["hawking radiation"], existing=[], now=NOW)
    assert web.calls.count("api.openalex.org") == 1  # no retry inside the turn
    busy = next(entry for entry in first.searched if entry["adapter"] == "openalex")
    assert "busy" in busy["error"] and "31 s" in busy["error"] and first.new  # arXiv still supplied sources
    assert 25 < retrieve.COOLDOWNS["openalex"] - time.monotonic() <= 31
    web.calls.clear()
    second = retriever(web).run(conn, needs=["papers"], queries=["hawking radiation"], existing=[], now=NOW)
    assert "api.openalex.org" not in web.calls and any("left it alone" in entry.get("error", "") for entry in second.searched)  # still paused: not asked again
    retrieve.COOLDOWNS["openalex"] = time.monotonic() - 1
    web.calls.clear()
    retriever(web).run(conn, needs=["papers"], queries=["hawking radiation"], existing=[], now=NOW)
    assert "api.openalex.org" in web.calls  # the pause ended


def test_a_slow_adapter_does_not_hold_the_turn_past_the_total_timeout():
    conn = make_db()
    config = ModelConfig.load()
    config.discuss["retrieval_timeout_seconds"] = 0.3

    def handler(request):
        if request.url.host == "api.openalex.org":
            time.sleep(1.2)
        return httpx.Response(200, content=fixture("arxiv_atom.xml") if request.url.host == "export.arxiv.org" else fixture("openalex_works.json"))

    started = time.monotonic()
    result = retriever(handler, config=config).run(conn, needs=["papers"], queries=["hawking radiation"], existing=[], now=NOW)
    assert time.monotonic() - started < 1.0
    assert next(entry for entry in result.searched if entry["adapter"] == "openalex")["error"] == "did not answer in time" and result.new


# ---------- merging, ranking, caps ----------


def test_the_same_paper_from_arxiv_and_openalex_is_one_source_with_the_best_of_both():
    conn = make_db()
    web = Web(arxiv_file="arxiv_parikh.xml")
    result = retriever(web).run(conn, needs=["papers"], queries=["hawking radiation tunneling"], existing=[], now=NOW)
    tunnelling = [c for c in result.new if "Tunneling" in c.title]
    assert len(tunnelling) == 1  # arXiv's journal DOI is OpenAlex's DOI: one paper
    paper = tunnelling[0]
    assert paper.kind == "arxiv" and paper.url == "https://arxiv.org/abs/hep-th/9907001" and paper.doi == "10.1103/physrevlett.85.5042"
    assert paper.venue == "Phys.Rev.Lett.85:5042-5045,2000" and paper.published == "1999-07-01" and "WKB" in paper.excerpt
    assert result.found == 3 and len(result.new) == 2  # 1 arXiv + 2 OpenAlex found, one of them the same paper


def test_merge_matches_by_url_doi_and_arxiv_id_and_fills_gaps_from_the_other_candidate():
    a = Candidate(kind="arxiv", url="https://arxiv.org/abs/2301.12345", title="Paper", arxiv_id="2301.12345", venue="arXiv hep-th", adapter="arxiv", queries=["q1"])
    b = Candidate(kind="openalex", url="https://doi.org/10.1/x", title="Paper", doi="10.1/x", arxiv_id="2301.12345", venue="Journal of X", authors="A. B.", published="2023", adapter="openalex", queries=["q2"])
    c = Candidate(kind="semantic_scholar", url="https://doi.org/10.1/x", title="Paper", doi="10.1/x", adapter="semantic_scholar")
    d = Candidate(kind="openalex", url="https://doi.org/10.2/y", title="Another", doi="10.2/y", adapter="openalex")
    merged = retrieve.merge([a, b, c, d])
    assert len(merged) == 2
    paper = next(m for m in merged if m.title == "Paper")
    assert paper.kind == "arxiv" and paper.venue == "Journal of X" and paper.authors == "A. B." and paper.doi == "10.1/x" and paper.queries == ["q1", "q2"]
    only_a, only_c = Candidate(kind="arxiv", url="https://arxiv.org/abs/2301.12345v2", title="P", adapter="arxiv"), Candidate(kind="openalex", url="https://doi.org/10.48550/arXiv.2301.12345", title="P", adapter="openalex")
    assert len(retrieve.merge([only_a, only_c])) == 1  # an arXiv DOI is recognised as the arXiv id


def test_at_most_five_new_sources_with_no_adapter_filling_the_list_and_stable_for_known_ones():
    conn = make_db()
    source = add_source(conn, "AI Lab", domains=("ai",))
    for number in range(4):
        add_item(conn, f"Hawking radiation notes {number}", source=source, content="Hawking radiation and black holes.")
    web = Web()
    result = retriever(web).run(conn, needs=["papers"], queries=["hawking radiation"], existing=[], now=NOW)
    assert len(result.new) == 5
    counts = {kind: sum(1 for c in result.new if c.adapter == kind) for kind in ("library", "arxiv", "openalex")}
    assert counts["library"] <= retrieve.LIBRARY_CAP and max(counts.values()) <= retrieve.PER_ADAPTER_CAP
    # sources already in the discussion are not new: they come back as `known` ordinals
    rows = [{"kind": c.kind, "url": c.url, "title": c.title, "ordinal": n} for n, c in enumerate(result.new, start=1)]
    again = retriever(web).run(conn, needs=["papers"], queries=["hawking radiation"], existing=rows, now=NOW)
    assert not {c.url for c in again.new} & {row["url"] for row in rows} and set(again.known) <= {1, 2, 3, 4, 5} and again.known


def test_ranking_prefers_the_adapter_that_fits_the_need_then_overlap_then_recency_for_current():
    now = NOW
    paper = Candidate(kind="arxiv", url="https://arxiv.org/abs/2001.00001", title="Black hole evaporation", excerpt="about evaporation", adapter="arxiv", published="2020-01-01")
    wiki = Candidate(kind="wikipedia", url="https://en.wikipedia.org/wiki/X", title="Black hole evaporation", excerpt="about evaporation", adapter="wikipedia")
    own = Candidate(kind="library", url="https://example.org/a", title="Something unrelated", excerpt="text", adapter="library", item_id=1)
    assert retrieve.score(paper, ["black hole evaporation"], ["papers"], now) > retrieve.score(wiki, ["black hole evaporation"], ["papers"], now)
    assert retrieve.score(wiki, ["black hole evaporation"], ["background"], now) > retrieve.score(paper, ["black hole evaporation"], ["background"], now)
    assert retrieve.score(paper, ["black hole evaporation"], ["papers"], now) > retrieve.score(own, ["black hole evaporation"], ["papers"], now)  # overlap
    old = Candidate(**{**paper.__dict__, "published": "2005-01-01", "url": "https://arxiv.org/abs/0501.00001"})
    assert retrieve.score(paper, ["black hole"], ["current"], now) > retrieve.score(old, ["black hole"], ["current"], now)  # recency counts only for `current`
    assert retrieve.score(paper, ["black hole"], ["papers"], now) == retrieve.score(old, ["black hole"], ["papers"], now)
    assert retrieve.score(Candidate(**{**paper.__dict__, "excerpt": ""}), ["black hole"], ["papers"], now) < retrieve.score(paper, ["black hole"], ["papers"], now)  # no abstract ranks lower


# ---------- the router ----------


def discussion_row(conn, title="Black holes are not quite black"):
    anchor = Anchor.from_item(conn, add_item(conn, title, content="Hawking radiation is thermal."))
    return store.get(conn, store.create(conn, anchor, NOW))


def owner_row(conn, discussion, text):
    return conn.execute("SELECT * FROM discussion_messages WHERE id = ?", (store.add_message(conn, discussion["id"], "owner", text, NOW),)).fetchone()


def decide(conn, text, *responses, private=(), on_slow=None):
    llm = ScriptedLLM(*responses) if responses else None
    discussion = store.get(conn, 1) or discussion_row(conn)
    meter = Meter(llm, ModelConfig.load()) if llm else None
    return route.decide(conn, meter, ModelConfig.load(), discussion, owner_row(conn, discussion, text), private=private, on_slow=on_slow), llm


@pytest.fixture
def conn():
    connection = make_db()
    add_source(connection, "AI Lab", domains=("ai",))
    discussion_row(connection)
    return connection


def test_explicit_requests_force_retrieval_whatever_the_model_said(conn):
    said_answer = {"action": "answer", "needs": [], "queries": [], "refers_to_sources": [], "reason": "conceptual"}
    for text in ("find me the original papers on this", "Give me some references", "any recent work on this?", "Is it still true that information is lost?",
                 "what should I be reading next", "what is the latest on the information paradox", "Can you cite sources for that?"):
        decided, _ = decide(conn, text, said_answer)
        assert decided.action == "retrieve" and decided.overridden == "retrieve-words", text
        assert decided.queries and decided.needs, text
    decided, _ = decide(conn, "is this still true today?", said_answer)
    assert decided.needs == ["current"]
    decided, _ = decide(conn, "find me the original papers on this", said_answer)
    assert decided.needs == ["papers"] and "paper" not in decided.queries[0].lower().split()  # words of the request are not search terms
    decided, _ = decide(conn, "Who first proved the area theorem?", {"action": "retrieve", "needs": ["papers"], "queries": ["original papers on the area theorem", "papers"], "refers_to_sources": [], "reason": ""})
    assert decided.queries == ["on the area theorem", "papers"]  # request words go when something is left; a bare one is kept rather than send nothing


def test_a_paper_in_the_singular_or_open_source_is_not_a_request_for_more_reading(conn):
    answer_json = {"action": "answer", "needs": [], "queries": [], "refers_to_sources": [], "reason": "about the article"}
    for text in ("Explain this paper's main argument to me", "Is this an open source project?", "Why does the temperature rise as the mass falls?"):
        decided, _ = decide(conn, text, answer_json)
        assert decided.action == "answer" and decided.overridden == "", text


def test_a_conceptual_message_is_answered_directly_and_a_model_retrieve_is_honoured_with_cleaned_queries(conn):
    decided, llm = decide(conn, "Why does the temperature go up as the mass goes down?",
                          {"action": "answer", "needs": ["papers"], "queries": ["x"], "refers_to_sources": [], "reason": "pure explanation"})
    assert decided.action == "answer" and decided.reason == "pure explanation"
    long = "one two three four five six seven eight nine ten eleven twelve thirteen fourteen"
    decided, llm = decide(conn, "Who first proved the area theorem?",
                          {"action": "retrieve", "needs": ["papers", "nonsense"], "queries": [long, "Hawking area theorem", "hawking area theorem", "third", "fourth"], "refers_to_sources": [],
                           "reason": "a fact worth checking"})
    assert decided.action == "retrieve" and decided.overridden == "" and decided.needs == ["papers"]
    assert decided.queries[0] == "one two three four five six seven eight nine ten eleven twelve" and len(decided.queries) == route.MAX_QUERIES
    assert [query.lower() for query in decided.queries].count("hawking area theorem") == 1
    request = llm.calls[0]
    assert request["retries"] == 0 and request["model"] == "openai/gpt-oss-20b" and request["schema_name"] == "discussion_route"
    assert request["schema"]["required"] == ["action", "needs", "queries", "refers_to_sources", "reason"] and "Who first proved" in request["user"]


def test_a_short_pure_follow_up_is_answered_without_calling_the_model(conn):
    for text in ("why?", "Go on", "example?", "Really?", "ok", "tell me more", "More"):
        decided, llm = decide(conn, text, {"action": "retrieve", "needs": ["papers"], "queries": ["a b"], "refers_to_sources": [], "reason": ""})
        assert decided.action == "answer" and decided.overridden == "short-follow-up" and llm.calls == [], text
    decided, llm = decide(conn, "why is the sky blue", {"action": "answer", "needs": [], "queries": [], "refers_to_sources": [], "reason": "ok"})
    assert len(llm.calls) == 1  # a short new question still goes to the router
    decided, llm = decide(conn, "latest?", {"action": "answer", "needs": [], "queries": [], "refers_to_sources": [], "reason": ""})
    assert decided.action == "retrieve"  # an explicit word beats the short-message rule


def test_a_router_failure_means_answer_directly_and_never_an_error(conn):
    for failure in (LLMUnavailable("down"), LLMRateLimited("free tier busy", retry_after=40)):
        decided, _ = decide(conn, "How do black holes lose mass?", failure)
        assert decided.action == "answer" and decided.error
    decided, _ = decide(conn, "How do black holes lose mass?", {"action": "retrieve"})  # malformed: required fields missing
    assert decided.action == "retrieve" and decided.queries  # a retrieve with no usable queries gets safe ones from the owner's own words
    decided, _ = decide(conn, "How do black holes lose mass?", "not a dict")
    assert decided.action == "answer"
    decided, _ = decide(conn, "How do black holes lose mass?")  # no model configured at all
    assert decided.action == "answer"


def test_deterministic_overrides_still_apply_when_the_router_fails_with_queries_from_the_owners_words(conn):
    decided, _ = decide(conn, "find me the original papers on Hawking radiation entropy", LLMRateLimited("busy", retry_after=30))
    assert decided.action == "retrieve" and decided.error and decided.queries == ["hawking radiation entropy"]


def test_the_router_gets_the_existing_sources_and_validates_the_numbers_it_returns(conn):
    discussion = store.get(conn, 1)
    store.add_sources(conn, 1, [Candidate(kind="arxiv", url="https://arxiv.org/abs/1", title="First paper", excerpt="x"), Candidate(kind="arxiv", url="https://arxiv.org/abs/2", title="Second paper", excerpt="y")], None, NOW)
    decided, llm = decide(conn, "What did that second paper conclude?", {"action": "answer", "needs": [], "queries": [], "refers_to_sources": [2, 9, "x"], "reason": "refers back"})
    assert decided.refers == [2] and "[2] Second paper" in llm.calls[0]["user"]
    decided, _ = decide(conn, "Compare [1] with the other one", {"action": "answer", "needs": [], "queries": [], "refers_to_sources": [], "reason": ""})
    assert decided.refers == [1]  # a number the owner wrote is understood without the model
    decided, _ = decide(conn, "What about source 7?", {"action": "answer", "needs": [], "queries": [], "refers_to_sources": [], "reason": ""})
    assert decided.refers == []   # there is no source 7


def test_queries_with_the_owners_private_terms_are_never_sent(conn):
    private = ("exampleuniversity",)
    decided, _ = decide(conn, "Who first proved the area theorem?",
                        {"action": "retrieve", "needs": ["papers"], "queries": ["ExampleUniversity black hole group", "area theorem proof"], "refers_to_sources": [], "reason": ""}, private=private)
    assert decided.queries == ["area theorem proof"] and decided.dropped_queries == 1
    decided, _ = decide(conn, "find me papers by the ExampleUniversity group on this",
                        {"action": "retrieve", "needs": ["papers"], "queries": ["ExampleUniversity group papers"], "refers_to_sources": [], "reason": ""}, private=private)
    assert all("exampleuniversity" not in query.lower() for query in decided.queries)
    assert decided.record()["queries_dropped_private"] >= 1


def test_private_terms_come_from_the_owners_git_ignored_files_and_are_empty_without_them(tmp_path):
    privacy.private_terms.cache_clear()
    assert privacy.private_terms(tmp_path) == ()
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "personal.toml").write_text('[university]\nname = "Example Institute of Testing"\nshort = "EIT"\n', encoding="utf-8")
    privacy.private_terms.cache_clear()
    assert privacy.private_terms(tmp_path) == ("example institute of testing",)  # "EIT" is too short to be a safe match
    assert privacy.has_private_term("papers from the Example Institute of Testing", privacy.private_terms(tmp_path)) and not privacy.has_private_term("black holes", ("example",))
    privacy.private_terms.cache_clear()


def test_the_routing_status_is_only_sent_when_the_router_is_slow(conn):
    told = []
    slow_answer = lambda request: (time.sleep(0.7), {"action": "answer", "needs": [], "queries": [], "refers_to_sources": [], "reason": ""})[1]  # noqa: E731
    decide(conn, "How do black holes lose mass?", slow_answer, on_slow=lambda: told.append("slow"))
    assert told == ["slow"]
    told.clear()
    decide(conn, "How do black holes lose mass?", {"action": "answer", "needs": [], "queries": [], "refers_to_sources": [], "reason": ""}, on_slow=lambda: told.append("slow"))
    time.sleep(0.6)
    assert told == []  # a quick router never announces itself, even after the timer's moment has passed


def test_openalex_asks_for_more_than_it_keeps_and_prefers_the_much_cited_work_among_close_matches():
    seen = []

    def handler(request):
        seen.append(request.url.params)
        return httpx.Response(200, content=fixture("openalex_works.json"))

    found = openalex.search(make_ctx(handler), "Hawking radiation", limit=1)
    assert seen[0]["per-page"] == "3" and "cited_by_count" in seen[0]["select"] and len(found) == 1
    recent = Candidate(kind="openalex", url="https://doi.org/10.1/recent", title="Recent mention", adapter="openalex", cited_by=2)
    founding = Candidate(kind="openalex", url="https://doi.org/10.1/founding", title="The founding paper", adapter="openalex", cited_by=9000)
    assert [c.title for c in openalex.rerank([recent, founding], 2)] == ["The founding paper", "Recent mention"]
    first_hit = Candidate(kind="openalex", url="https://doi.org/10.1/a", title="A", adapter="openalex", cited_by=5)
    others = [Candidate(kind="openalex", url=f"https://doi.org/10.1/{n}", title=str(n), adapter="openalex", cited_by=20) for n in range(14)]
    assert openalex.rerank([first_hit, *others], 3)[0].title == "A"  # a few citations do not beat a clear relevance lead
