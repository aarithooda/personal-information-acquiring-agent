"""Shared fixtures for the Curiosity tests: recorded Wikipedia responses, a scripted HTTP transport, and fakes.

No test here reaches the network (tests/conftest.py enforces it) and none builds the real model client: the model is always
a scripted fake. The no-paid-calls test pins that.
"""

import json
from datetime import datetime, timezone
from pathlib import Path

import httpx

from pia.curiosity.wikipedia import ImageInfo, PageInfo, PageText, SearchHit, Wikipedia, WikipediaError, parse_article

FIXTURES = Path(__file__).parent / "fixtures" / "curiosity" / "wikipedia"
NOW = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)

ARTICLES = ["antikythera", "braess", "great_oxidation", "prisoners_dilemma", "godel", "double_slit", "halting", "tardigrade", "roman_concrete",
            "linear_b", "tragedy_commons", "olbers", "ship_theseus", "germ_theory"]


def fixture_json(slug: str, name: str) -> dict:
    return json.loads((FIXTURES / slug / f"{name}.json").read_text(encoding="utf-8")) if slug else json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def fixture_html(slug: str) -> str:
    return (FIXTURES / slug / "parsoid.html").read_text(encoding="utf-8")


def negatives() -> dict:
    return json.loads((FIXTURES / "negatives_query.json").read_text(encoding="utf-8"))


def wiki_client(handler, **options) -> Wikipedia:
    """A Wikipedia client over a scripted transport: no pacing, no real sleeping."""
    options.setdefault("min_interval", 0)
    options.setdefault("sleep", lambda seconds: None)
    return Wikipedia(httpx.Client(transport=httpx.MockTransport(handler)), **options)


def json_response(data: dict, status: int = 200, headers: dict | None = None) -> httpx.Response:
    return httpx.Response(status, json=data, headers=headers or {})


class FakeWikipedia:
    """An in-memory stand-in for `Wikipedia`, for the pipeline tests. `entries` maps a title to its facts."""

    def __init__(self, entries: dict[str, dict] | None = None):
        self.entries = entries or {}
        self.calls: list[tuple] = []
        self.fail: set[str] = set()  # method names that raise WikipediaError
        self._cursor = 0  # search results are served once each, like pages of a real result list
        self.page = 4  # hits per search, so a fill does not use up the whole catalogue in one call

    def add(self, title: str, *, key: str | None = None, size: int = 60000, views: int = 5000, text: str | None = None, field: str = "mathematics", **extra):
        self.entries[title] = {"title": title, "key": key or f"wd:Q{abs(hash(title)) % 100000}", "size": size, "views": views,
                               "text": text or f"{title} is a concept. " * 40, "field": field, **extra}
        return self.entries[title]

    def _check(self, name: str) -> None:
        self.calls.append((name,))
        if name in self.fail:
            raise WikipediaError(f"{name} is down")

    def search(self, query, *, limit=20, offset=0, sort="relevance"):
        self._check("search")
        self.calls.append(("search-query", query, sort, offset))
        titles = [t for t, e in self.entries.items() if not e.get("hidden")][self._cursor : self._cursor + min(limit, self.page)]
        self._cursor += min(limit, self.page)
        return [SearchHit(t, abs(hash(t)) % 100000, self.entries[t]["size"], self.entries[t]["size"] // 9) for t in titles]

    def resolve(self, titles, excluded_categories):
        self._check("resolve")
        out = []
        for asked in titles:
            entry = self.entries.get(asked) or next((e for e in self.entries.values() if asked in e.get("aliases", ())), None)
            if entry is None:
                out.append(PageInfo(asked=asked, title=asked, missing=True))
                continue
            pageid = int(entry["key"].removeprefix("enwiki:")) if entry["key"].startswith("enwiki:") else abs(hash(entry["title"])) % 100000
            out.append(PageInfo(asked=asked, title=entry["title"], pageid=pageid, length=entry["size"], revid=111, wikidata=entry["key"].removeprefix("wd:") if entry["key"].startswith("wd:") else None,
                                disambiguation=entry.get("disambiguation", False), redirected=asked != entry["title"],
                                excluded_categories=list(entry.get("categories", []))))
        return out

    def pageviews(self, title, now, days=30):
        self._check("pageviews")
        entry = self.entries.get(title)
        return entry["views"] if entry else None

    def intros(self, titles, chars=1200):
        self._check("intros")
        return {t: self.entries[t]["text"][:chars] for t in titles if t in self.entries and self.entries[t].get("text") is not None}

    def page_text(self, title):
        self._check("page_text")
        entry = self.entries[title]
        return PageText(title=entry["title"], pageid=1, revid=222, wikidata=entry["key"].removeprefix("wd:"), text=entry["text"])

    def article(self, title):
        self._check("article")
        entry = self.entries[title]
        if "html" in entry:
            return parse_article(entry["html"])
        from pia.curiosity.wikipedia import Article

        return Article(citations=entry.get("citations", []), links=entry.get("links", []), categories=[], reference_count=entry.get("refs", 30))

    def lead_image(self, title, *, width=800):
        self._check("lead_image")
        entry = self.entries[title]
        return entry.get("image")


__all__ = ["ARTICLES", "FIXTURES", "NOW", "FakeWikipedia", "ImageInfo", "fixture_html", "fixture_json", "json_response", "negatives", "wiki_client"]


MAIN_TABLES = ("domains", "topics", "items", "item_topics", "item_domains", "item_sources", "judgements", "briefs", "item_texts", "relations", "feedback", "events",
               "notifications", "opportunities", "sources", "organisations")


def main_snapshot(conn) -> dict:
    """Every row of every table the main feeds own. Curiosity must leave all of it exactly as it was."""
    return {table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2")] for table in MAIN_TABLES}
