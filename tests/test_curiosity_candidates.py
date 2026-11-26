"""The field pool (G1): filters, identity and dedup (docs/curiosity/PLAN.md, 7.2, 8.5, 15 M2). No network."""

import random

from pia.curiosity import candidates, fields, store
from tests.curiosity_helpers import NOW, FakeWikipedia
from tests.platform_helpers import make_db

CONFIG = fields.load()


def fill(conn, wiki, slug="mathematics", want=5, seed=1):
    return candidates.fill_pool(conn, wiki, CONFIG, slug, want, NOW, rng=random.Random(seed))


def test_the_query_for_a_field_uses_its_labels_and_narrows_by_its_terms():
    assert candidates.field_query(CONFIG, "mathematics") == "articletopic:mathematics"
    strategy = candidates.field_query(CONFIG, "strategy")
    assert strategy.startswith("articletopic:mathematics|business-and-economics (") and '"game theory"' in strategy and " OR paradox" in strategy


def test_good_candidates_are_added_with_their_key_quality_and_field():
    conn, wiki = make_db(), FakeWikipedia()
    wiki.add("Braess's paradox", key="wd:Q1")
    wiki.add("Halting problem", key="wd:Q2", size=48000, views=9000)
    report = fill(conn, wiki)
    assert report.added == 2 and len(report.ids) == 2
    concept = store.concept_by_key(conn, "wd:Q2")
    assert concept["title"] == "Halting problem" and concept["field"] == "mathematics" and concept["origin"] == "pool" and concept["status"] == "candidate"
    assert concept["quality"]["views30"] == 9000 and concept["quality"]["bytes"] == 48000 and concept["quality"]["tier"] in (1, 2)


def test_lists_timelines_years_and_event_titles_are_never_candidates():
    conn, wiki = make_db(), FakeWikipedia()
    for title in ("List of unsolved problems in physics", "Timeline of the history of mathematics", "Outline of physics", "1969", "2024 United States presidential election"):
        wiki.add(title)
    wiki.add("Antikythera mechanism", key="wd:Q9")
    report = fill(conn, wiki)
    assert [store.get_concept(conn, i)["title"] for i in report.ids] == ["Antikythera mechanism"]
    assert report.skipped.get("title", 0) >= 5


def test_disambiguation_living_people_and_current_event_categories_are_rejected():
    conn, wiki = make_db(), FakeWikipedia()
    wiki.add("Mercury", disambiguation=True)
    wiki.add("Terence Tao", categories=["Category:Living people"])
    wiki.add("A current event", categories=["Category:Ongoing events"])
    wiki.add("Gödel's incompleteness theorems", key="wd:Q7")
    report = fill(conn, wiki)
    assert report.added == 1 and report.skipped["disambiguation"] == 1 and report.skipped["category"] == 2


def test_small_and_obscure_articles_are_skipped_before_they_cost_anything():
    conn, wiki = make_db(), FakeWikipedia()
    wiki.add("A stub", size=2000)
    wiki.add("An unread article", views=12)
    wiki.add("No view data", views=0)
    wiki.entries["No view data"]["views"] = None
    wiki.add("Prisoner's dilemma", key="wd:Q5")
    report = fill(conn, wiki)
    assert report.added == 1 and report.skipped["small"] >= 1 and report.skipped["obscure"] == 2
    assert not any(call[0] == "pageviews" for call in wiki.calls[:2])  # size is checked from the search hit, before any per-article request


def test_a_redirect_pair_and_a_renamed_article_are_one_concept_by_wikidata_id():
    conn, wiki = make_db(), FakeWikipedia()
    wiki.add("Prisoner's dilemma", key="wd:Q1")
    wiki.add("Prisoner dilemma", key="wd:Q1")  # the redirect: same Wikidata item
    report = fill(conn, wiki)
    assert report.added == 1 and report.skipped["duplicate"] == 1
    assert conn.execute("SELECT COUNT(*) FROM cur_concepts").fetchone()[0] == 1
    again = fill(conn, wiki)  # a second fill does not add it again either
    assert again.added == 0 and conn.execute("SELECT COUNT(*) FROM cur_concepts").fetchone()[0] == 1


def test_a_concept_in_any_state_is_never_added_again():
    conn, wiki = make_db(), FakeWikipedia()
    wiki.add("Braess's paradox", key="wd:Q1")
    first = fill(conn, wiki)
    store.set_concept_status(conn, first.ids[0], "used", NOW)
    assert fill(conn, wiki).added == 0
    store.set_concept_status(conn, first.ids[0], "rejected", NOW, reason="dull")
    assert fill(conn, wiki).added == 0


def test_an_article_with_no_wikidata_item_is_keyed_by_page_id():
    conn, wiki = make_db(), FakeWikipedia()
    wiki.add("Obscure idea", key="enwiki:4242")
    report = fill(conn, wiki)
    assert store.get_concept(conn, report.ids[0])["key"] == "enwiki:4242"


def test_filling_stops_at_the_requested_count():
    conn, wiki = make_db(), FakeWikipedia()
    for n in range(12):
        wiki.add(f"Concept number {n}", key=f"wd:Q{100 + n}")
    assert fill(conn, wiki, want=3).added == 3
    assert conn.execute("SELECT COUNT(*) FROM cur_concepts").fetchone()[0] == 3


def test_both_tiers_are_used_featured_and_good_first_then_the_most_linked():
    conn, wiki = make_db(), FakeWikipedia()
    fill(conn, wiki, want=50, seed=3)
    queries = [call for call in wiki.calls if call[0] == "search-query"]
    assert queries[0][2] == "random" and 'hastemplate:"' in queries[0][1]
    assert any(call[2] == "incoming_links_desc" and "hastemplate" not in call[1] for call in queries)


def test_a_wikipedia_outage_returns_quietly_with_what_was_found():
    conn, wiki = make_db(), FakeWikipedia()
    wiki.add("Braess's paradox", key="wd:Q1")
    wiki.fail.add("search")
    report = fill(conn, wiki)
    assert report.added == 0
    wiki.fail.clear()
    wiki.fail.add("resolve")
    assert fill(conn, wiki).added == 0
    wiki.fail.clear()
    wiki.fail.add("pageviews")
    assert fill(conn, wiki).added == 0  # no page-view data means no candidate, never a crash


def test_the_pool_fill_calls_no_model():
    conn, wiki = make_db(), FakeWikipedia()
    wiki.add("Braess's paradox", key="wd:Q1")
    fill(conn, wiki)
    assert conn.execute("SELECT COUNT(*) FROM llm_usage").fetchone()[0] == 0


def test_a_small_fill_takes_from_both_tiers_not_only_featured_and_good():
    conn, wiki = make_db(), FakeWikipedia()
    for n in range(12):
        wiki.add(f"Concept number {n}", key=f"wd:Q{200 + n}")
    report = fill(conn, wiki, want=4)
    tiers = sorted(store.get_concept(conn, i)["quality"]["tier"] for i in report.ids)
    assert tiers == [1, 1, 2, 2]
