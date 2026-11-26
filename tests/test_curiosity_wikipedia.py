"""The Wikipedia client and its parsers, on recorded responses (docs/curiosity/PLAN.md, 7.4, 15 M2). No network."""

import json

import httpx
import pytest

from pia.curiosity import wikipedia as w
from pia.curiosity.wikipedia import Wikipedia, WikipediaError
from tests.curiosity_helpers import ARTICLES, NOW, fixture_html, fixture_json, json_response, negatives, wiki_client

EXCLUDED = ["Living people", "Disambiguation pages", "Set index articles", "Lists", "Ongoing events", "Current events"]


# ---------- the parsers ----------


def test_resolving_a_redirect_gives_the_canonical_title_and_a_wikidata_key():
    data = fixture_json("prisoners_dilemma", "query")
    [info] = w.parse_resolve(data, ["Prisoner dilemma"], EXCLUDED)
    assert info.asked == "Prisoner dilemma" and info.title == "Prisoner's dilemma" and info.redirected
    assert info.wikidata and info.key == f"wd:{info.wikidata}"
    assert info.length > 10000 and info.revid and not info.disambiguation and not info.missing


def test_a_redirect_pair_resolves_to_the_same_key():
    canonical = w.parse_resolve(fixture_json("prisoners_dilemma", "query"), ["Prisoner dilemma"], EXCLUDED)[0]
    # the same page asked for by its canonical title (the recorded response is reused: only the key matters)
    again = w.parse_resolve({"query": {"pages": fixture_json("prisoners_dilemma", "query")["query"]["pages"]}}, ["Prisoner's dilemma"], EXCLUDED)[0]
    assert canonical.key == again.key and again.title == canonical.title and not again.redirected


def test_missing_disambiguation_living_person_and_event_pages_are_flagged():
    infos = {info.asked: info for info in w.parse_resolve(negatives(), ["Timeline of the history of mathematics", "Mercury (disambiguation)", "Terence Tao", "1969", "Python (programming language)"], EXCLUDED)}
    assert infos["Timeline of the history of mathematics"].missing and infos["Timeline of the history of mathematics"].key is None
    assert infos["Mercury (disambiguation)"].disambiguation and infos["Mercury (disambiguation)"].redirected
    assert infos["Terence Tao"].excluded_categories == ["Living people"]
    assert infos["1969"].key.startswith("wd:") and not infos["1969"].excluded_categories
    assert infos["Python (programming language)"].key == "wd:Q28865"


def test_a_page_without_a_wikidata_item_falls_back_to_the_page_id():
    info = w.PageInfo(asked="X", title="X", pageid=777)
    assert info.key == "enwiki:777"


def test_page_text_parsing_keeps_title_revision_and_extract():
    found = w.parse_page_text(fixture_json("antikythera", "query"))
    assert found.title == "Antikythera mechanism" and found.pageid and found.revid and found.wikidata
    assert "Antikythera" in found.text and len(found.text) > 1000


def test_an_empty_or_missing_extract_is_none():
    assert w.parse_page_text({"query": {"pages": {"-1": {"title": "X", "missing": ""}}}}) is None
    assert w.parse_page_text({"query": {"pages": {"5": {"pageid": 5, "title": "X", "extract": ""}}}}) is None


def test_intros_are_keyed_by_the_title_asked_even_through_redirects_and_cut_to_length():
    data = {"query": {"redirects": [{"from": "Prisoner dilemma", "to": "Prisoner's dilemma"}],
                      "pages": {"1": {"pageid": 1, "title": "Prisoner's dilemma", "extract": "A  game\nin which " + "x" * 3000}, "-1": {"title": "Nope", "missing": ""}}}}
    got = w.parse_intros(data, ["Prisoner dilemma", "Nope"], 100)
    assert list(got) == ["Prisoner dilemma"] and len(got["Prisoner dilemma"]) == 100 and got["Prisoner dilemma"].startswith("A game in which")


@pytest.mark.parametrize("slug", ARTICLES)
def test_every_recorded_article_parses_into_citations_links_and_categories(slug):
    article = w.parse_article(fixture_html(slug))
    assert article.reference_count >= 10
    assert article.citations, "at least one citation with a DOI, an ISBN or a URL"
    assert len(article.citations) <= w.MAX_CITATIONS and len(article.links) <= w.MAX_LINKS
    assert article.categories
    for citation in article.citations:
        assert citation["doi"] or citation["isbn"] or citation["url"]
        assert citation["url"] is None or citation["url"].startswith(("http://", "https://"))
    for link in article.links:
        assert ":" not in link and link  # main namespace only


def test_citations_carry_doi_isbn_title_year_and_kind():
    article = w.parse_article(fixture_html("braess"))
    by_doi = {c["doi"]: c for c in article.citations if c["doi"]}
    paper = by_doi["10.1007/bf01918335"]
    assert paper["title"].startswith("Über ein Paradoxon") and paper["year"] == "1968" and paper["kind"] == "paper" and paper["authors"].startswith("Braess")
    book = next(c for c in article.citations if c["isbn"] == "9783540046684")
    assert book["kind"] == "book" and book["year"] == "1969" and book["publisher"]
    assert all(c["doi"] is None or c["doi"].startswith("10.") for c in article.citations)


def test_identifier_hosts_are_not_taken_as_the_citation_url():
    article = w.parse_article(fixture_html("braess"))
    paper = next(c for c in article.citations if c["doi"] == "10.1007/bf01918335")
    assert paper["url"] == "https://doi.org/10.1007/bf01918335"  # not the worldcat ISSN or the semantic scholar link
    assert not any("worldcat" in (c["url"] or "") or "semanticscholar" in (c["url"] or "") for c in article.citations)


def test_internal_links_are_article_titles_in_order_without_namespaces_or_anchors():
    article = w.parse_article(fixture_html("braess"))
    assert "Nash equilibrium" in article.links and "Arthur Cecil Pigou" in article.links
    assert all("#" not in link and "Category" not in link for link in article.links)
    assert len(article.links) == len(set(article.links))


def test_a_reference_with_no_link_is_not_a_citation():
    html = ('<ol class="mw-references references"><li><span class="mw-reference-text">Plain note with no link at all.</span></li>'
            '<li><span class="mw-reference-text"><cite class="citation web cs1"><a rel="mw:ExtLink nofollow" href="https://example.org/a">A page</a></cite></span></li></ol>')
    article = w.parse_article(html)
    assert article.reference_count == 2 and [c["url"] for c in article.citations] == ["https://example.org/a"]


def test_citations_are_deduplicated_and_capped():
    item = '<li><span class="mw-reference-text"><cite class="citation web cs1"><a rel="mw:ExtLink nofollow" href="https://example.org/{n}">t</a></cite></span></li>'
    html = '<ol class="mw-references references">' + "".join(item.format(n=n % 60) for n in range(100)) + "</ol>"
    article = w.parse_article(html)
    assert len(article.citations) == w.MAX_CITATIONS and len({c["url"] for c in article.citations}) == w.MAX_CITATIONS


def test_a_style_block_inside_a_reference_does_not_leak_into_its_text():
    html = ('<ol class="mw-references references"><li><span class="mw-reference-text"><style>.x{color:red}</style>'
            '<cite class="citation book cs1">Smith (2001). A Book. <a href="./Special:BookSources/0-19-852663-6">0-19-852663-6</a></cite></span></li></ol>')
    [citation] = w.parse_article(html).citations
    assert "color" not in citation["text"] and citation["isbn"] == "0198526636"


def test_script_injection_in_reference_text_stays_inert_text():
    html = ('<ol class="mw-references references"><li><span class="mw-reference-text"><cite class="citation web cs1">'
            '<a rel="mw:ExtLink" href="javascript:alert(1)">x</a><a rel="mw:ExtLink" href="https://example.org/ok">&lt;script&gt;alert(1)&lt;/script&gt;</a></cite></span></li></ol>')
    [citation] = w.parse_article(html).citations
    assert citation["url"] == "https://example.org/ok"  # a javascript: link is never taken


def test_image_licence_decides_whether_an_image_may_be_stored():
    free = w.parse_image_info(fixture_json("antikythera", "imageinfo"), "Antikythera_Fragment_A_(Front).webp")
    assert free.free and free.licence.startswith("CC") and free.url.startswith("https://") and free.credit
    nonfree = {"query": {"pages": {"1": {"imageinfo": [{"url": "https://x/y.jpg", "thumburl": "https://x/y.jpg", "size": 10, "mime": "image/jpeg",
                                                         "extmetadata": {"LicenseShortName": {"value": "Fair use"}, "NonFree": {"value": "true"}}}]}}}}
    assert not w.parse_image_info(nonfree, "y.jpg").free
    pd = {"query": {"pages": {"1": {"imageinfo": [{"url": "https://x/y.jpg", "size": 10, "mime": "image/jpeg", "extmetadata": {"LicenseShortName": {"value": "Public domain"}}}]}}}}
    assert w.parse_image_info(pd, "y.jpg").free
    assert w.parse_image_info({"query": {"pages": {"1": {"missing": ""}}}}, "z.jpg") is None


def test_recorded_image_info_for_every_article_with_a_lead_image_parses():
    for slug in ARTICLES:
        try:
            data = fixture_json(slug, "imageinfo")
        except FileNotFoundError:
            continue  # not every article has a lead image
        info = w.parse_image_info(data, "x")
        assert info is None or info.licence or not info.free


# ---------- the client ----------


def test_search_sends_the_expected_request_with_maxlag_and_a_generic_user_agent():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return json_response({"query": {"search": [{"title": "Braess's paradox", "pageid": 826885, "size": 31000, "wordcount": 4000}]}})

    hits = wiki_client(handler).search("articletopic:mathematics", limit=99, offset=40, sort="incoming_links_desc")
    request = seen[0]
    assert request.url.params["maxlag"] == "5" and request.url.params["srsort"] == "incoming_links_desc" and request.url.params["sroffset"] == "40"
    assert request.url.params["srlimit"] == "50" and request.url.params["srnamespace"] == "0"
    assert hits[0].title == "Braess's paradox" and hits[0].size == 31000
    agent = request.headers["user-agent"]
    assert agent.startswith("PIA-Curiosity/") and "http" in agent  # Wikimedia refuses a User-Agent without a URL
    assert "@" not in agent and "aarit" not in agent.lower()


def test_the_user_agent_can_be_overridden_from_the_environment():
    assert w.user_agent({"PIA_WIKIPEDIA_USER_AGENT": "Mine/1.0 (https://example.org)"}) == "Mine/1.0 (https://example.org)"
    assert w.user_agent({}) == w.DEFAULT_USER_AGENT


def test_requests_are_paced_one_at_a_time():
    sleeps, now = [], [100.0]

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    client = wiki_client(lambda request: json_response({"query": {"search": []}}), min_interval=1.5, sleep=sleep, clock=lambda: now[0])
    client.search("a")
    client.search("b")
    client.search("c")
    assert sleeps and all(abs(s - 1.5) < 1e-6 for s in sleeps) and len(sleeps) == 2  # the first request needs no wait


def test_a_429_is_retried_after_the_server_directed_wait():
    calls, sleeps = [], []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "7"}, text="slow down")
        return json_response({"query": {"search": []}})

    assert wiki_client(handler, sleep=sleeps.append).search("a") == []
    assert len(calls) == 2 and 7.0 in sleeps


def test_a_maxlag_error_waits_and_asks_again_then_gives_up_politely():
    calls = []

    def lagging(request):
        calls.append(1)
        return json_response({"error": {"code": "maxlag", "info": "waiting"}}, headers={"Retry-After": "3"})

    with pytest.raises(WikipediaError, match="lagging"):
        wiki_client(lagging).search("a")
    assert len(calls) == 3

    def recovers(request):
        return json_response({"error": {"code": "maxlag"}}, headers={"Retry-After": "3"}) if len(calls) < 5 else json_response({"query": {"search": []}})

    def counting(request):
        calls.append(1)
        return recovers(request)

    assert wiki_client(counting).search("a") == []


def test_other_api_errors_and_server_failures_raise_wikipedia_error():
    with pytest.raises(WikipediaError, match="badvalue"):
        wiki_client(lambda r: json_response({"error": {"code": "badvalue"}})).search("a")
    with pytest.raises(WikipediaError):
        wiki_client(lambda r: httpx.Response(404, text="nope")).search("a")
    with pytest.raises(WikipediaError):
        wiki_client(lambda r: httpx.Response(200, text="<html>not json</html>", headers={"content-type": "text/html"})).search("a")


def test_resolve_sends_the_exclusion_categories_and_parses_the_answer():
    seen = []

    def handler(request):
        seen.append(request)
        return json_response(fixture_json("prisoners_dilemma", "query"))

    [info] = wiki_client(handler).resolve(["Prisoner dilemma"], EXCLUDED)
    assert info.title == "Prisoner's dilemma"
    assert "Category:Living people" in seen[0].url.params["clcategories"] and seen[0].url.params["redirects"] == "1"
    assert wiki_client(handler).resolve([], EXCLUDED) == []


def test_pageviews_sum_the_daily_counts_and_a_404_means_no_record():
    data = fixture_json("antikythera", "pageviews")

    def handler(request):
        if "Missing" in str(request.url):
            return httpx.Response(404, json={"title": "Not found"})
        assert "/per-article/en.wikipedia/all-access/user/Antikythera_mechanism/daily/20261021/20261119" in str(request.url)
        return json_response(data)

    client = wiki_client(handler)
    assert client.pageviews("Antikythera mechanism", NOW) == sum(item["views"] for item in data["items"]) > 100
    assert client.pageviews("Missing page", NOW) is None


def test_the_article_endpoint_is_asked_by_title_and_parsed():
    def handler(request):
        assert request.url.raw_path.decode().endswith("/page/html/Braess%27s_paradox")
        return httpx.Response(200, text=fixture_html("braess"), headers={"content-type": "text/html"})

    article = wiki_client(handler).article("Braess's paradox")
    assert any(c["doi"] == "10.1007/bf01918335" for c in article.citations)


def test_lead_image_looks_up_the_page_image_then_its_licence():
    def handler(request):
        params = request.url.params
        if params.get("prop") == "pageimages":
            return json_response({"query": {"pages": {"1": {"pageimage": "Antikythera_Fragment_A_(Front).webp"}}}})
        assert params["titles"].startswith("File:")
        return json_response(fixture_json("antikythera", "imageinfo"))

    image = wiki_client(handler).lead_image("Antikythera mechanism")
    assert image.free and image.mime == "image/webp"
    assert wiki_client(lambda r: json_response({"query": {"pages": {"1": {"title": "X"}}}})).lead_image("X") is None


def test_article_urls_are_https_and_escaped():
    assert w.article_url("Braess's paradox") == "https://en.wikipedia.org/wiki/Braess's_paradox"
    assert w.article_url("A b/c") == "https://en.wikipedia.org/wiki/A_b%2Fc"
    json.dumps(w.SearchHit("t", 1).__dict__)


def test_a_json_answer_with_a_broken_body_is_a_wikipedia_error_not_a_crash():
    with pytest.raises(WikipediaError, match="not JSON"):
        wiki_client(lambda r: httpx.Response(200, content=b"{not json", headers={"content-type": "application/json"})).search("a")


def test_one_shared_client_per_http_client_keeps_the_pacing():
    http = httpx.Client(transport=httpx.MockTransport(lambda r: json_response({})))
    assert w.shared(http) is w.shared(http) and w.shared(http) is not w.shared(httpx.Client(transport=httpx.MockTransport(lambda r: json_response({}))))


def test_links_in_a_hatnote_are_not_related_concepts():
    html = ('<div role="note" class="hatnote navigation-not-searchable">For the footballer, see <a rel="mw:WikiLink" href="./Someone_(footballer)">him</a>.<div><a rel="mw:WikiLink" href="./Nested">n</a></div></div>'
            '<div><p><a rel="mw:WikiLink" href="./Real_concept">real</a></p></div>')
    assert w.parse_article(html).links == ["Real concept"]
