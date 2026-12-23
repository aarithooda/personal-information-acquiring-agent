"""Today: which few stories the owner sees first, what they missed while away, and a surprise.

Arithmetic and SQL over what is already stored: nothing here calls a model or the network.

The ranking (pia.intel.score) says how good each item is. This module decides how good items make a good PAGE:
  one story once      other coverage is listed under the story, and a story already read does not come back
  stories first       at most one research paper or repository, and last; a paper that is big news counts as a story
  variety             at most two stories from one space
"""

import json
import random
import re
import sqlite3
from datetime import datetime, timedelta

from pia.intel.relate import SAME_STORY_DAYS, jaccard, title_tokens
from pia.store.db import days_ago, get_setting, iso, parse_ts, set_setting
from pia.store.queries import FEED_COLUMNS, _attach_topics

BRIEFING_MAX = 7  # one across the page and three pairs beneath it
PER_SPACE = 2
MIN_REPO_STARS = 1000
MAX_EXTRAS = 1  # research papers and code repositories together
TALKED_ABOUT = {"upvotes": 10, "points": 20, "stars": MIN_REPO_STARS}  # enough for an extra to earn its place before another story
LEAD_KINDS = ("article", "news", "release", "announcement")
WINDOW_DAYS = 10
POOL = 300  # how far down the ranking to look
BIG_NEWS_POINTS = 250  # on Hacker News: the point at which a paper is being discussed far outside its field

VISIT_GAP = timedelta(hours=6)  # quiet for this long: the next look is a new visit
AWAY_AFTER = timedelta(days=2)
AWAY_MAX_DAYS = 30

SURPRISE_DAYS = 60
SURPRISE_PER_SPACE = 10
SURPRISE_KINDS = ("article", "news")

INTRO_MIN, INTRO_MAX = 60, 240

_CANDIDATE_COLUMNS = f"""{FEED_COLUMNS}, SUBSTR(COALESCE(i.content, ''), 1, 1500) AS opening"""
_SHOWABLE = "i.read_at IS NULL AND i.dismissed_at IS NULL AND i.muted = 0 AND COALESCE(d.weight, 1) > 0"


# ---------- one story, however many outlets ----------


def same_story(a: set[str], b: set[str]) -> bool:
    """Do two titles tell the same story? Near-identical, or one contains nearly all of the other ("Quoting X" and
    "X on Y"). Four shared words at least, so that two instalments of one series are not merged."""
    shared = len(a & b)
    if shared < 2 and not (shared and len(a) == len(b) == 1):
        return False
    return jaccard(a, b) >= 0.6 or (shared >= 4 and shared / min(len(a), len(b)) >= 0.75)


def same_subject(a: set[str], b: set[str]) -> bool:
    """Looser: a follow-up or a second angle. Not merged into the story, but not given another place beside it."""
    shared = len(a & b)
    return shared >= 3 and shared / min(len(a), len(b)) >= 0.5


class _Story:
    def __init__(self, row: sqlite3.Row, tokens: set[str]):
        self.rows, self.tokens, self.ids = [row], [tokens], {row["id"]}

    def add(self, row: sqlite3.Row, tokens: set[str]) -> None:
        self.rows.append(row)
        self.tokens.append(tokens)
        self.ids.add(row["id"])

    def covers(self, row: sqlite3.Row, tokens: set[str], linked: set[int]) -> bool:
        if linked & self.ids:
            return True
        return any(same_story(tokens, mine) and _days_apart(row, other) <= SAME_STORY_DAYS for mine, other in zip(self.tokens, self.rows))


def _days_apart(a: sqlite3.Row, b: sqlite3.Row) -> float:
    return abs((parse_ts(a["sort_at"]) - parse_ts(b["sort_at"])).total_seconds()) / 86400


def _story_links(conn: sqlite3.Connection) -> dict[int, set[int]]:
    links: dict[int, set[int]] = {}
    for a, b in conn.execute("SELECT item_id, other_id FROM relations WHERE kind = 'same_story'"):
        links.setdefault(a, set()).add(b)
        links.setdefault(b, set()).add(a)
    return links


def _group(rows: list[sqlite3.Row], links: dict[int, set[int]]) -> list[_Story]:
    stories: list[_Story] = []
    for row in rows:  # best first, so a story is placed by its best-ranked telling
        tokens = title_tokens(row["title"])
        for story in stories:
            if story.covers(row, tokens, links.get(row["id"], set())):
                story.add(row, tokens)
                break
        else:
            stories.append(_Story(row, tokens))
    return stories


def _already_seen(conn: sqlite3.Connection, now: datetime) -> list[_Story]:
    """What the owner recently read or dismissed: another outlet's telling of it is not news to them."""
    rows = conn.execute("SELECT id, title, sort_at FROM items WHERE COALESCE(dismissed_at, read_at) >= ? ORDER BY COALESCE(dismissed_at, read_at) DESC LIMIT 400",
                        (days_ago(now, 2 * SAME_STORY_DAYS),)).fetchall()
    return [_Story(row, title_tokens(row["title"])) for row in rows]


# ---------- a readable opening ----------


def opening_lines(text: str) -> str | None:
    """The source's own first sentences, for an item nobody has summarised. Whole sentences where they fit,
    otherwise cut at a word with an ellipsis. None when there is too little text to help."""
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) < INTRO_MIN:
        return None
    if len(text) <= INTRO_MAX:
        return text
    head = text[:INTRO_MAX]
    ends = [match.end() for match in re.finditer(r"[a-z0-9)’”\"][.!?][”\"’)]?(?=\s+[A-Z“\"‘])", head)]
    if ends and ends[-1] >= INTRO_MIN:
        return head[:ends[-1]]
    return head[:head.rfind(" ")].rstrip(" ,;:-–—") + "…"


def _has_intro(row: sqlite3.Row) -> bool:
    return bool(row["summary"]) or opening_lines(row["opening"]) is not None


def _present(conn: sqlite3.Connection, picks: list[tuple[sqlite3.Row, list[sqlite3.Row]]]) -> list[dict]:
    items = _attach_topics(conn, [row for row, _ in picks])
    for item, (row, others) in zip(items, picks):
        item["opening"] = None if row["summary"] else opening_lines(row["opening"])
        also, named = [], {row["source_name"]}
        for other in others:
            if other["source_name"] not in named:
                named.add(other["source_name"])
                also.append({"id": other["id"], "source": other["source_name"], "title": other["title"]})
        for (name,) in conn.execute("SELECT source_name FROM item_sources WHERE item_id = ? ORDER BY seen_at", (row["id"],)):
            if name not in named:  # the same page, met through another source: there is no second item to open
                named.add(name)
                also.append({"id": None, "source": name, "title": item["title"]})
        item["also"] = also[:4]
    return items


# ---------- the briefing ----------


def _signal(row: sqlite3.Row, key: str) -> float:
    value = json.loads(row["signals"]).get(key)
    return float(value) if isinstance(value, (int, float)) else 0.0


def big_news(story: _Story) -> bool:
    """Is a paper news? Only if people outside its field took it up: a large discussion, or coverage that is not itself
    a paper listing (one paper in three arXiv categories is still one paper)."""
    return any(_signal(row, "points") >= BIG_NEWS_POINTS for row in story.rows) or any(row["kind"] not in ("paper", "repo") for row in story.rows)


def _candidates(conn: sqlite3.Connection, now: datetime, since: str | None) -> list[sqlite3.Row]:
    """The normal page ranks with freshness. Catching up ranks by score alone: what mattered most in the gap, not
    what came last."""
    today = now.date().isoformat()
    recent, order = ("i.sort_at >= ?", "i.score DESC") if since else ("(i.sort_at >= ? OR i.context_boost > 0.02)", "i.rank DESC")
    return conn.execute(
        f"""SELECT {_CANDIDATE_COLUMNS} FROM items i LEFT JOIN domains d ON d.id = i.domain_id
            LEFT JOIN opportunities o ON o.item_id = i.id
            WHERE {_SHOWABLE} AND {recent} AND (o.deadline IS NULL OR o.deadline >= ?)
            ORDER BY {order}, i.id DESC LIMIT {POOL}""", (since or days_ago(now, WINDOW_DAYS), today)).fetchall()


def briefing(conn: sqlite3.Connection, now: datetime, *, since: str | None = None, limit: int = BRIEFING_MAX) -> list[dict]:
    """The numbered stories on Today. `since`: catch up on everything after this moment instead."""
    return _choose(conn, now, since, limit)[0]


def _choose(conn: sqlite3.Connection, now: datetime, since: str | None, limit: int) -> tuple[list[dict], set[int]]:
    """The stories, and the ids of the further tellings that the rest of the page should leave out."""
    links = _story_links(conn)
    seen = _already_seen(conn, now)
    fresh, repeats = [], set()  # fresh: (story, the telling to show), best first
    for story in _group(_candidates(conn, now, since), links):
        if any(old.covers(row, tokens, links.get(row["id"], set())) for row, tokens in zip(story.rows, story.tokens) for old in seen):
            repeats |= story.ids
            continue
        # Show a telling that says something: a bare link gives way to coverage with a summary or text.
        shown = next((row for row in story.rows if _has_intro(row)), story.rows[0])
        fresh.append((story, shown))
        repeats |= story.ids - {shown["id"]}

    # Stories fill the page first. The last place goes to one paper or repository that people are talking about;
    # without one, to another story. So a paper never takes a story's place in its space.
    picks, per_space = [], {}

    def take(entry) -> None:
        picks.append(entry)
        per_space[entry[1]["domain_slug"]] = per_space.get(entry[1]["domain_slug"], 0) + 1

    def is_story(entry) -> bool:
        return entry[1]["kind"] != "repo" and (entry[1]["kind"] != "paper" or big_news(entry[0]))

    def room(entry) -> bool:
        return (entry not in picks and per_space.get(entry[1]["domain_slug"], 0) < PER_SPACE
                and not any(same_subject(mine, theirs) for mine in entry[0].tokens for pick, _ in picks for theirs in pick.tokens))

    def shelf(entry) -> bool:  # an extra worth showing at all
        return not is_story(entry) and (entry[1]["kind"] != "repo" or _signal(entry[1], "stars") >= MIN_REPO_STARS)

    def fill(wanted, up_to: int) -> None:
        for entry in fresh:
            if len(picks) >= up_to:
                return
            if wanted(entry) and room(entry):
                take(entry)

    fill(is_story, limit - 1)
    told = len(picks)
    fill(lambda entry: shelf(entry) and any(_signal(entry[1], key) >= least for key, least in TALKED_ABOUT.items()), min(limit, told + MAX_EXTRAS))
    fill(is_story, limit)
    if not told:  # a library of nothing but papers still deserves a page
        fill(shelf, limit)
    elif len(picks) < limit and not any(shelf(entry) for entry in picks):  # a quiet day: any one extra will do
        fill(shelf, len(picks) + MAX_EXTRAS)

    # The largest headline goes to a story with something to read under it, if one ranks near the top.
    lead = next((i for i, (_, row) in enumerate(picks[:4]) if row["kind"] in LEAD_KINDS and _has_intro(row)), 0)
    if lead:
        picks.insert(0, picks.pop(lead))
    return _present(conn, [(row, [other for other in story.rows if other is not row]) for story, row in picks]), repeats


# ---------- while you were away ----------


def record_visit(conn: sqlite3.Connection, now: datetime) -> dict:
    """The owner is looking at Today. Looks less than VISIT_GAP apart are one visit, so a reload keeps the catch-up."""
    visit = get_setting(conn, "visit") or {}
    seen = parse_ts(visit.get("seen"))
    if seen is None:  # the first visit this version sees: the last thing the owner did stands in for the last visit
        seen = parse_ts(conn.execute("SELECT MAX(created_at) FROM events").fetchone()[0])
        visit = {"since": iso(seen) if seen else None, "started": iso(now)}
    elif now - seen >= VISIT_GAP:
        visit = {"since": iso(seen), "started": iso(now)}
    visit["seen"] = iso(now)
    set_setting(conn, "visit", visit)
    conn.commit()
    return visit


def away(conn: sqlite3.Connection, now: datetime) -> dict | None:
    """The gap before the current visit, if it was long enough to have missed things: {since, days, missed}."""
    visit = get_setting(conn, "visit") or {}
    since, started = parse_ts(visit.get("since")), parse_ts(visit.get("started"))
    if since is None or started is None or started - since < AWAY_AFTER or now - started > timedelta(days=1):
        return None
    start = max(iso(since), days_ago(now, AWAY_MAX_DAYS))
    return {"since": start, "days": (started - since).days,
            "missed": conn.execute("SELECT COUNT(*) FROM items WHERE sort_at >= ?", (start,)).fetchone()[0]}


def home(conn: sqlite3.Connection, now: datetime) -> dict:
    """The catch-up when there was a gap and it holds something worth reading, otherwise the normal briefing."""
    gap = away(conn, now)
    if gap:
        items, repeats = _choose(conn, now, gap["since"], BRIEFING_MAX)
        if items:
            return {"featured": items, "away": gap, "repeats": sorted(repeats)}
    items, repeats = _choose(conn, now, None, BRIEFING_MAX)
    return {"featured": items, "away": None, "repeats": sorted(repeats)}


# ---------- surprise me ----------


def surprise(conn: sqlite3.Connection, now: datetime, *, exclude: set[int] = frozenset(), rng: random.Random | None = None) -> dict | None:
    """One good story the owner has not seen. The space is drawn first and evenly, so the small spaces get their turn;
    then one of its best stories, so a surprise is never the bottom of the pile."""
    rng = rng or random.Random()
    rows = conn.execute(
        f"""SELECT {_CANDIDATE_COLUMNS} FROM items i LEFT JOIN domains d ON d.id = i.domain_id
            WHERE {_SHOWABLE} AND i.domain_id IS NOT NULL AND i.sort_at >= ? AND i.kind IN ({','.join('?' * len(SURPRISE_KINDS))})
            ORDER BY i.score DESC, i.id DESC""", (days_ago(now, SURPRISE_DAYS), *SURPRISE_KINDS)).fetchall()
    spaces: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        best = spaces.setdefault(row["domain_slug"], [])
        if len(best) < SURPRISE_PER_SPACE and row["id"] not in exclude and _has_intro(row):
            best.append(row)
    spaces = {slug: best for slug, best in spaces.items() if best}
    if not spaces:
        return None
    row = rng.choice(spaces[rng.choice(sorted(spaces))])
    return _present(conn, [(row, [])])[0]
