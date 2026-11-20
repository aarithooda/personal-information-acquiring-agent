"""arXiv through its public API (HTTPS, Atom).

Two facts from the M0 checks shape this file. First, `all:hawking radiation` means `all:hawking OR all:radiation`
(tens of thousands of hits), so a query is always built as `all:w1 AND all:w2 ...` (or one quoted phrase). Second,
arXiv asks for at most one request every three seconds, so every call goes through a module-level throttle that
sleeps, and a turn never makes more than a couple of calls. A third fact came in M3: the API can take 3 to 15 s to answer
on a slow day, so the 8 s timeout is sometimes reached; that is reported in the search line, never hidden. No sort
parameter is sent (relevance is the default, and asking for it explicitly was the slower request).
"""

import re
import threading
import time

import feedparser

from pia.discuss.retrieve.base import AdapterError, Candidate, Context, arxiv_id_from, author_line, clean_text, get, keywords

NAME = "arxiv"
ENDPOINT = "https://export.arxiv.org/api/query"
MAX_TERMS = 5          # more required words than this and an AND query matches almost nothing
THROTTLE_SECONDS = 3.0
_QUOTED = re.compile(r'"([^"]{3,120})"')


class Throttle:
    """At least `gap` seconds between the starts of two requests, across threads. `clock` and `sleep` can be replaced in tests."""

    def __init__(self, gap: float, clock=time.monotonic, sleep=time.sleep):
        self.gap, self.clock, self.sleep = gap, clock, sleep
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self, deadline: float) -> None:
        """Wait for our turn. Gives up (AdapterError) if the wait would run past `deadline` (a monotonic time)."""
        with self._lock:
            start = max(self.clock(), self._next)
            if start > deadline:
                raise AdapterError("was asked too recently to be asked again")
            self._next = start + self.gap
        delay = start - self.clock()
        if delay > 0:
            self.sleep(delay)


THROTTLE = Throttle(THROTTLE_SECONDS)


def build_query(query: str) -> str:
    """`all:w1 AND all:w2 ...` from the topic words, or `all:"phrase"` when the query has a quoted phrase."""
    phrase = _QUOTED.search(query)
    if phrase:
        return f'all:"{" ".join(phrase.group(1).split())}"'
    terms = [re.sub(r"[^\w-]", "", term) for term in keywords(query, limit=MAX_TERMS * 2)]
    terms = [term for term in terms if term][:MAX_TERMS]
    if not terms:
        raise AdapterError("had nothing to search for")
    return " AND ".join(f"all:{term}" for term in terms)


def search(ctx: Context, query: str, limit: int = 5) -> list[Candidate]:
    search_query = build_query(query)
    THROTTLE.wait(ctx.deadline)
    response = get(ctx, ENDPOINT, params={"search_query": search_query, "start": 0, "max_results": limit})
    return parse(response.content)


def parse(content: bytes) -> list[Candidate]:
    feed = feedparser.parse(content)
    if not feed.entries and (feed.bozo or not feed.feed):
        raise AdapterError("sent a reply PIA could not read")
    found: list[Candidate] = []
    for entry in feed.entries:
        identifier = arxiv_id_from(entry.get("id", ""))
        title = clean_text(entry.get("title", ""), 300)
        if not identifier or not title:
            continue  # an entry with no identifier or title cannot be cited
        names = [author.get("name", "") for author in entry.get("authors", [])]
        published = (entry.get("published") or "")[:10]
        venue = clean_text(entry.get("arxiv_journal_ref", ""), 160) or "arXiv " + ((entry.get("arxiv_primary_category") or {}).get("term") or "preprint")
        found.append(Candidate(
            kind=NAME, url=f"https://arxiv.org/abs/{identifier}", title=title, authors=author_line(names), venue=venue, published=published,
            excerpt=clean_text(entry.get("summary", "")), doi=(entry.get("arxiv_doi") or "").strip().lower(), arxiv_id=identifier, adapter=NAME))
    return found
