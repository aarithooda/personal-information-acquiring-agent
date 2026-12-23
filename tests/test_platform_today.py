"""Today: one story once, stories before papers, variety, catching up after a gap, and Surprise me."""

import random

import pytest

from pia.intel import learn
from pia.intel.relate import title_tokens
from pia.store import db, today
from tests.platform_helpers import NOW, add_item, add_source, days, make_db

TEXT = "A readable first sentence that says what happened. A second sentence follows it with more detail for the reader."


@pytest.fixture
def conn():
    conn = make_db()
    for name, domain in (("AI Lab", "ai"), ("Other AI", "ai"), ("Maths blog", "mathematics"), ("Dev blog", "software")):
        add_source(conn, name, domains=(domain,), url=f"https://{name.replace(' ', '').lower()}.example/feed")
    return conn


def put(conn, title, source="AI Lab", *, rank=0.5, kind="article", content=TEXT, when=NOW, **extra):
    """An item with a rank and kind set directly, so each test states exactly what the page has to choose from."""
    item_id = add_item(conn, title, source=conn.execute("SELECT * FROM sources WHERE name = ?", (source,)).fetchone(), content=content, published=when, acquired=when, **extra)
    conn.execute("UPDATE items SET rank = ?, score = ?, kind = ?, muted = 0 WHERE id = ?", (rank, rank, kind, item_id))
    conn.commit()
    return item_id


def ids(items):
    return [item["id"] for item in items]


# ---------- one story once ----------


@pytest.mark.parametrize("a, b, same", [
    ("Joint statement from Anthropic and OpenAI on recent advances in cryptography", "Quoting Joint statement from OpenAI and Anthropic", True),
    ("SpaceX catches the Starship to end Flight 15", "SpaceX catches Starship to end Flight 15", True),
    ("Creating tables in Datasette (Datasette Advent Day 3)", "Datasette Charts: Datasette Advent Day 2", False),
    ("Gaia", "Gaia", True),
    ("A proof about primes", "Rust 2.0 released", False),
])
def test_when_two_headlines_are_the_same_story(a, b, same):
    assert today.same_story(title_tokens(a), title_tokens(b)) is same


def test_other_coverage_is_listed_under_the_story_and_a_bare_link_gives_way_to_a_telling_with_text(conn):
    bare = put(conn, "Joint statement from Anthropic and OpenAI on recent advances in cryptography", rank=0.9, content=None)
    told = put(conn, "Quoting Joint statement from OpenAI and Anthropic", "Other AI", rank=0.8)
    [story] = today.briefing(conn, NOW)
    assert story["id"] == told and story["also"] == [{"id": bare, "source": "AI Lab", "title": "Joint statement from Anthropic and OpenAI on recent advances in cryptography"}]


def test_a_story_already_read_or_dismissed_does_not_return_through_another_outlet(conn):
    first = put(conn, "SpaceX catches the Starship to end Flight 15", rank=0.9)
    second = put(conn, "SpaceX catches Starship to end Flight 15", "Other AI", rank=0.8)
    assert today.home(conn, NOW)["repeats"] == [second]
    learn.set_item_state(conn, first, NOW, read=True)
    assert today.home(conn, NOW) == {"featured": [], "away": None, "repeats": [second]}  # nor lower down the page


def test_the_same_title_weeks_apart_is_not_listed_as_other_coverage(conn):
    old = put(conn, "Weekly notes on compilers and languages", rank=0.9, when=NOW - days(20))
    put(conn, "Weekly notes on compilers and languages", "Dev blog", rank=0.8)
    [item] = today.briefing(conn, NOW, since=db.iso(NOW - days(25)))
    assert item["id"] == old and item["also"] == []


def test_a_second_angle_on_the_same_subject_leaves_its_place_to_something_else(conn):
    lead = put(conn, "Joint statement on recent advances in cryptography", rank=0.9)
    put(conn, "Joint statement on transition to post-quantum cryptography", "Other AI", rank=0.8)
    other = put(conn, "Knots and surfaces", "Maths blog", rank=0.3)
    assert ids(today.briefing(conn, NOW)) == [lead, other]


# ---------- the mix ----------

WORDS = ["apple", "bridge", "candle", "desert", "engine", "forest", "garden", "harbour", "island", "jungle"]


def test_one_paper_at_most_and_it_never_takes_a_storys_place(conn):
    papers = [put(conn, f"{word} paper", rank=0.9 - n / 100, kind="paper", signals={"upvotes": 50}) for n, word in enumerate(WORDS[:4])]
    stories = [put(conn, f"{word} story", source, rank=0.4 - n / 100) for n, (word, source) in enumerate(zip(WORDS[4:8], ["AI Lab", "Maths blog", "Maths blog", "Dev blog"]))]
    picks = today.briefing(conn, NOW)
    assert ids(picks)[:4] == stories and [i for i in ids(picks) if i in papers] == [papers[0]] and len(picks) == 5


def test_an_obscure_paper_waits_while_there_are_stories_to_tell(conn):
    paper = put(conn, "apple paper", "Dev blog", rank=0.9, kind="paper")
    stories = [put(conn, f"{word} story", source, rank=0.4 - n / 100) for n, (word, source) in enumerate(zip(WORDS[1:7], ["AI Lab", "Other AI", "Maths blog", "Maths blog", "Dev blog", "Dev blog"]))]
    assert ids(today.briefing(conn, NOW)) == stories
    learn.set_item_state(conn, stories[-1], NOW, read=True)
    assert ids(today.briefing(conn, NOW))[-1] == paper  # a quiet day: there is room


def test_a_paper_that_is_big_news_is_a_story(conn):
    big = put(conn, "apple paper", rank=0.9, kind="paper", signals={"points": 900})
    small = put(conn, "bridge paper", "Maths blog", rank=0.8, kind="paper")
    assert ids(today.briefing(conn, NOW)) == [big, small]


def test_a_paper_listed_in_several_places_is_still_a_paper_until_a_news_outlet_covers_it(conn):
    title = "Signals not verdicts for agents"
    paper = put(conn, title, rank=0.9, kind="paper")
    put(conn, title, "Other AI", rank=0.8, kind="paper", url="https://example.org/listing-two")
    put(conn, title, "Dev blog", rank=0.7, kind="paper", url="https://example.org/listing-three")
    story = put(conn, "knots story", "Maths blog", rank=0.2)
    assert ids(today.briefing(conn, NOW)) == [story, paper]
    outlet = add_source(conn, "Science news", domains=("ai",), url="https://sciencenews.example/feed")["name"]
    put(conn, title, outlet, rank=0.6, kind="news")
    assert ids(today.briefing(conn, NOW))[0] == story and today.big_news(today._group(today._candidates(conn, NOW, None), {})[0])


def test_a_library_of_only_papers_still_fills_the_page(conn):
    for word, source in zip(WORDS, ["AI Lab", "AI Lab", "AI Lab", "Maths blog", "Maths blog", "Dev blog"]):
        put(conn, f"{word} paper", source, kind="paper")
    assert len(today.briefing(conn, NOW)) == 5  # two a space


def test_no_space_takes_more_than_two_places_and_hidden_spaces_none(conn):
    for n, word in enumerate(WORDS[:5]):
        put(conn, f"{word} story", rank=0.9 - n / 100)
    maths = put(conn, "knots story", "Maths blog", rank=0.1)
    picks = today.briefing(conn, NOW)
    assert [item["domain"] for item in picks] == ["ai", "ai", "mathematics"]
    conn.execute("UPDATE domains SET weight = 0 WHERE slug = 'ai'")
    assert ids(today.briefing(conn, NOW)) == [maths]


def test_thin_repositories_stay_off_the_page(conn):
    put(conn, "someone/tiny", "Dev blog", rank=0.9, kind="repo", signals={"stars": 12})
    assert today.briefing(conn, NOW) == []


def test_the_lead_has_something_to_read_under_it(conn):
    bare = put(conn, "apple link", rank=0.9, content=None)
    told = put(conn, "bridge story", "Maths blog", rank=0.5)
    assert ids(today.briefing(conn, NOW)) == [told, bare]


# ---------- opening lines ----------


def test_opening_lines_keep_whole_sentences_or_cut_at_a_word():
    assert today.opening_lines("Too short.") is None and today.opening_lines(None) is None
    assert today.opening_lines(TEXT) == TEXT
    long = TEXT + " " + "And then a very long third sentence keeps going " * 10
    assert today.opening_lines(long) == TEXT
    cut = today.opening_lines("word " * 200)
    assert cut.endswith("word…") and len(cut) <= today.INTRO_MAX + 1


def test_a_summary_wins_over_the_opening_lines(conn):
    item_id = put(conn, "apple story")
    assert today.briefing(conn, NOW)[0]["opening"] == TEXT
    conn.execute("UPDATE items SET summary = 'Short.' WHERE id = ?", (item_id,))
    [item] = today.briefing(conn, NOW)
    assert item["summary"] == "Short." and item["opening"] is None


# ---------- while you were away ----------


def test_a_gap_of_days_brings_the_best_of_the_gap_and_a_reload_keeps_it(conn):
    put(conn, "apple story", rank=0.95, when=NOW - days(8))  # before the gap
    best = put(conn, "bridge story", "Maths blog", rank=0.8, when=NOW - days(3))
    today.record_visit(conn, NOW - days(4))
    assert today.away(conn, NOW - days(4)) is None  # the very first visit: nothing to compare with
    today.record_visit(conn, NOW)
    page = today.home(conn, NOW)
    assert ids(page["featured"]) == [best] and page["away"]["days"] == 4 and page["away"]["missed"] == 1
    later = NOW + days(0.01)
    today.record_visit(conn, later)
    assert today.home(conn, later)["away"]["days"] == 4
    tomorrow = NOW + days(1)
    today.record_visit(conn, tomorrow)
    assert today.home(conn, tomorrow)["away"] is None


def test_daily_visits_never_count_as_being_away(conn):
    for n in range(4):
        today.record_visit(conn, NOW + days(n))
        assert today.away(conn, NOW + days(n)) is None


def test_the_first_visit_uses_the_last_thing_the_owner_did(conn):
    item_id = put(conn, "apple story", when=NOW - days(6))
    learn.record_signal(conn, item_id, "open", NOW - days(5))
    today.record_visit(conn, NOW)
    assert today.away(conn, NOW)["days"] == 5


def test_a_very_long_gap_is_capped_and_an_empty_one_shows_the_normal_page(conn):
    today.record_visit(conn, NOW - days(200))
    today.record_visit(conn, NOW)
    gap = today.away(conn, NOW)
    assert gap["days"] == 200 and gap["since"] == db.iso(NOW - days(today.AWAY_MAX_DAYS))
    assert today.home(conn, NOW) == {"featured": [], "away": None, "repeats": []}


# ---------- surprise me ----------


def test_a_surprise_is_an_unseen_story_from_any_visible_space(conn):
    shown = {put(conn, "apple story"), put(conn, "knots story", "Maths blog")}
    read = put(conn, "bridge story", "Dev blog")
    learn.set_item_state(conn, read, NOW, read=True)
    put(conn, "candle paper", "Dev blog", kind="paper")
    put(conn, "desert link", "Dev blog", content=None)
    drawn = {today.surprise(conn, NOW, rng=random.Random(n))["id"] for n in range(30)}
    assert drawn == shown
    first, second = sorted(shown)
    assert today.surprise(conn, NOW, exclude={first})["id"] == second and today.surprise(conn, NOW, exclude=shown) is None


def test_a_small_space_is_drawn_as_often_as_a_busy_one(conn):
    for n, word in enumerate(WORDS):
        put(conn, f"{word} story", rank=0.9 - n / 100)
    put(conn, "knots story", "Maths blog", rank=0.1)
    drawn = [today.surprise(conn, NOW, rng=random.Random(n))["domain"] for n in range(200)]
    assert 60 < drawn.count("mathematics") < 140
