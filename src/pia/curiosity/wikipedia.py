"""A polite client for Wikipedia's free APIs, and the parsers for what comes back.

Rules (docs/curiosity/PLAN.md, 7.4 and 16.1): one request at a time, paced; `maxlag`; Retry-After honoured through
the shared retry layer; a generic User-Agent that names the tool and carries no personal detail (Wikimedia
refuses requests whose User-Agent has no URL, so the default points at the public API etiquette page; set
PIA_WIKIPEDIA_USER_AGENT to use your own contact). Everything fetched is untrusted data.

Parsing is deliberately separate from fetching, so the tests run on recorded responses with no network.
"""

import os
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from html.parser import HTMLParser
from urllib.parse import parse_qs, quote, unquote, urlsplit

import httpx

from pia.http import SourceError, request_with_retry

API = "https://en.wikipedia.org/w/api.php"
REST_HTML = "https://en.wikipedia.org/api/rest_v1/page/html/"
PAGEVIEWS = "https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/en.wikipedia/all-access/user/"
ARTICLE_URL = "https://en.wikipedia.org/wiki/"
DEFAULT_USER_AGENT = "PIA-Curiosity/0.1 (+https://www.mediawiki.org/wiki/API:Etiquette; low-volume personal reader)"
MAX_CITATIONS = 40
MAX_LINKS = 60
MIN_INTERVAL = 2.0  # seconds between requests: Wikimedia rate-limits search aggressively (M0 saw 429s at 1.5 s)

# Image licences PIA will store and serve (it keeps a private copy, so only freely licensed images qualify).
FREE_LICENCE = re.compile(r"^(CC[ -]?BY|CC[ -]?0|CC0|Public domain|PD\b|Attribution|GFDL|FAL\b|Free Art)", re.I)


class WikipediaError(Exception):
    """Wikipedia could not be asked or did not answer usefully. Safe to skip this concept for now."""


def user_agent(environ=os.environ) -> str:
    return environ.get("PIA_WIKIPEDIA_USER_AGENT") or DEFAULT_USER_AGENT


def article_url(title: str) -> str:
    return ARTICLE_URL + quote(title.replace(" ", "_"), safe="()_,'!*~:")


@dataclass
class SearchHit:
    title: str
    pageid: int
    size: int = 0
    wordcount: int = 0


@dataclass
class PageInfo:
    asked: str  # the title as requested, before normalisation and redirects
    title: str  # canonical title after redirects
    pageid: int | None = None
    length: int = 0
    revid: int | None = None
    wikidata: str | None = None
    disambiguation: bool = False
    missing: bool = False
    redirected: bool = False
    excluded_categories: list[str] = field(default_factory=list)

    @property
    def key(self) -> str | None:
        """The concept's identity: the Wikidata ID, or the page id when the article has none."""
        if self.wikidata:
            return f"wd:{self.wikidata}"
        return f"enwiki:{self.pageid}" if self.pageid else None


@dataclass
class PageText:
    title: str
    pageid: int
    revid: int | None
    wikidata: str | None
    text: str


@dataclass
class ImageInfo:
    filename: str
    url: str
    width: int
    height: int
    mime: str
    size: int
    credit: str
    licence: str
    free: bool
    description_url: str


@dataclass
class Article:
    """What the Parsoid HTML of one article yields."""

    citations: list[dict]
    links: list[str]
    categories: list[str]
    reference_count: int


# ---------------------------------------------------------------------------------------------------------
# The client
# ---------------------------------------------------------------------------------------------------------


class Wikipedia:
    def __init__(self, http: httpx.Client, *, min_interval: float = MIN_INTERVAL, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic, agent: str | None = None, maxlag: int = 5):
        self._http = http
        self._interval = min_interval
        self._sleep = sleep
        self._clock = clock
        self._agent = agent or user_agent()
        self._maxlag = maxlag
        self._last = 0.0
        self._lock = threading.Lock()  # one request at a time, across threads

    def _get(self, url: str, params: dict | None = None) -> httpx.Response:
        with self._lock:
            for attempt in range(3):
                wait = self._interval - (self._clock() - self._last)
                if wait > 0:
                    self._sleep(wait)
                try:
                    response = request_with_retry(self._http, "GET", url, params=params, headers={"User-Agent": self._agent, "Accept": "application/json, text/html"},
                                                  retries=3, max_wait=60, sleep=self._sleep)
                except SourceError as exc:
                    self._last = self._clock()
                    raise WikipediaError(str(exc)) from exc
                self._last = self._clock()
                if params is not None and "w/api.php" in url and response.headers.get("content-type", "").startswith("application/json"):
                    try:
                        error = (response.json() or {}).get("error") if response.content else None
                    except ValueError as exc:
                        raise WikipediaError("Wikipedia returned something that is not JSON") from exc
                    if error and error.get("code") == "maxlag":  # the replicas are lagging: wait and ask again
                        self._sleep(float(response.headers.get("Retry-After", "5") or 5))
                        continue
                    if error:
                        raise WikipediaError(f"Wikipedia API error: {error.get('code')}")
                return response
        raise WikipediaError("Wikipedia is lagging; try again later")

    def _api(self, **params) -> dict:
        params.update(format="json", maxlag=self._maxlag)
        try:
            return self._get(API, params).json()
        except ValueError as exc:
            raise WikipediaError("Wikipedia returned something that is not JSON") from exc

    # ----- search and identity -----

    def search(self, query: str, *, limit: int = 20, offset: int = 0, sort: str = "relevance") -> list[SearchHit]:
        data = self._api(action="query", list="search", srsearch=query, srnamespace=0, srlimit=max(1, min(limit, 50)), sroffset=max(0, offset),
                         srsort=sort, srprop="size|wordcount", srinfo="")
        return [SearchHit(hit["title"], hit["pageid"], hit.get("size", 0), hit.get("wordcount", 0)) for hit in data.get("query", {}).get("search", [])]

    def resolve(self, titles: list[str], excluded_categories: list[str]) -> list[PageInfo]:
        """Canonical title, page id, size, Wikidata ID, disambiguation flag and any excluded categories, for up to 50 titles."""
        if not titles:
            return []
        data = self._api(action="query", titles="|".join(titles[:50]), redirects=1, prop="info|pageprops|categories", ppprop="wikibase_item|disambiguation",
                         clcategories="|".join(f"Category:{name}" for name in excluded_categories), cllimit="max")
        return parse_resolve(data, titles[:50], excluded_categories)

    def page_text(self, title: str) -> PageText:
        data = self._api(action="query", titles=title, redirects=1, prop="extracts|info|pageprops", explaintext=1, exsectionformat="wiki", exlimit=1,
                         ppprop="wikibase_item")
        found = parse_page_text(data)
        if found is None:
            raise WikipediaError(f"no article text for {title!r}")
        return found

    def intros(self, titles: list[str], chars: int = 1200) -> dict[str, str]:
        """The opening of up to 20 articles in one request, keyed by the title as asked. Used to screen candidates cheaply."""
        asked = titles[:20]
        if not asked:
            return {}
        data = self._api(action="query", titles="|".join(asked), redirects=1, prop="extracts", exintro=1, explaintext=1, exlimit=len(asked))
        return parse_intros(data, asked, chars)

    def parsoid(self, title: str) -> str:
        return self._get(REST_HTML + quote(title.replace(" ", "_"), safe="")).text

    def article(self, title: str) -> Article:
        return parse_article(self.parsoid(title))

    def pageviews(self, title: str, now: datetime, days: int = 30) -> int | None:
        """Total views over the last `days`, or None when Wikimedia has no record."""
        end, start = now - timedelta(days=1), now - timedelta(days=days)
        url = f"{PAGEVIEWS}{quote(title.replace(' ', '_'), safe='')}/daily/{start:%Y%m%d}/{end:%Y%m%d}"
        try:
            data = self._get(url).json()
        except WikipediaError as exc:
            if "404" in str(exc):
                return None
            raise
        except ValueError:
            return None
        return sum(int(entry.get("views", 0)) for entry in data.get("items", []))

    def lead_image(self, title: str, *, width: int = 800) -> ImageInfo | None:
        data = self._api(action="query", titles=title, redirects=1, prop="pageimages", piprop="name")
        pages = _pages(data)
        name = pages[0].get("pageimage") if pages else None
        if not name:
            return None
        info = self._api(action="query", titles=f"File:{name}", prop="imageinfo", iiprop="url|size|mime|extmetadata", iiurlwidth=width,
                         iiextmetadatafilter="LicenseShortName|Artist|Credit|Copyrighted|UsageTerms|NonFree")
        return parse_image_info(info, name)


_shared: dict[int, "Wikipedia"] = {}


def shared(http: httpx.Client) -> "Wikipedia":
    """The one client for this HTTP client, so pacing and the one-at-a-time lock hold across worker cycles and Explore next requests."""
    key = id(http)
    if key not in _shared:
        _shared[key] = Wikipedia(http)
    return _shared[key]


# ---------------------------------------------------------------------------------------------------------
# Parsers for API responses
# ---------------------------------------------------------------------------------------------------------


def _norm(title: str) -> str:
    return title.replace("_", " ").strip()


def _pages(data: dict) -> list[dict]:
    """The pages of an action=query response (format version 1 keys them by page id)."""
    pages = data.get("query", {}).get("pages", {})
    return list(pages.values()) if isinstance(pages, dict) else list(pages)


def parse_resolve(data: dict, asked: list[str], excluded_categories: list[str]) -> list[PageInfo]:
    query = data.get("query", {})
    renamed: dict[str, str] = {}
    for step in (query.get("normalized", []), query.get("redirects", [])):  # asked -> normalised -> redirect target
        for entry in step:
            renamed[entry["from"]] = entry["to"]
    pages = {page["title"]: page for page in _pages(data)}
    excluded = {f"Category:{name}" for name in excluded_categories}
    out = []
    for original in asked:
        target, hops = original, 0
        while target in renamed and hops < 4:
            target, hops = renamed[target], hops + 1
        page = pages.get(target) or pages.get(_norm(target))
        if page is None:
            out.append(PageInfo(asked=original, title=_norm(target), missing=True))
            continue
        props = page.get("pageprops", {})
        out.append(PageInfo(
            asked=original, title=page["title"], pageid=page.get("pageid"), length=page.get("length", 0), revid=page.get("lastrevid"),
            wikidata=props.get("wikibase_item"), disambiguation="disambiguation" in props, missing="missing" in page or "pageid" not in page,
            redirected=target != original and _norm(target) != _norm(original),
            excluded_categories=[c["title"].removeprefix("Category:") for c in page.get("categories", []) if c.get("title") in excluded]))
    return out


def parse_intros(data: dict, asked: list[str], chars: int = 1200) -> dict[str, str]:
    query = data.get("query", {})
    renamed: dict[str, str] = {}
    for step in (query.get("normalized", []), query.get("redirects", [])):
        for entry in step:
            renamed[entry["from"]] = entry["to"]
    texts = {page["title"]: " ".join((page.get("extract") or "").split()) for page in _pages(data) if "missing" not in page}
    out = {}
    for original in asked:
        target, hops = original, 0
        while target in renamed and hops < 4:
            target, hops = renamed[target], hops + 1
        text = texts.get(target) or texts.get(_norm(target))
        if text:
            out[original] = text[:chars]
    return out


def parse_page_text(data: dict) -> PageText | None:
    pages = _pages(data)
    if not pages or "missing" in pages[0] or not pages[0].get("extract"):
        return None
    page = pages[0]
    return PageText(title=page["title"], pageid=page["pageid"], revid=page.get("lastrevid"), wikidata=page.get("pageprops", {}).get("wikibase_item"),
                    text=page["extract"])


def _strip_tags(value: str) -> str:
    return " ".join(re.sub(r"<[^>]+>", " ", value or "").replace("&nbsp;", " ").split())


def parse_image_info(data: dict, filename: str) -> ImageInfo | None:
    pages = _pages(data)
    infos = (pages[0].get("imageinfo") if pages else None) or []
    if not infos:
        return None
    info = infos[0]
    meta = {key: (value or {}).get("value", "") for key, value in (info.get("extmetadata") or {}).items()}
    licence = _strip_tags(meta.get("LicenseShortName", "")) or _strip_tags(meta.get("UsageTerms", ""))
    free = bool(FREE_LICENCE.match(licence)) and meta.get("NonFree", "").lower() not in ("true", "1", "yes")
    if licence == "" and meta.get("Copyrighted", "").lower() == "false":
        licence, free = "Public domain", True
    credit = _strip_tags(meta.get("Artist", "")) or _strip_tags(meta.get("Credit", ""))
    return ImageInfo(filename=filename, url=info.get("thumburl") or info.get("url", ""), width=info.get("thumbwidth") or info.get("width", 0),
                     height=info.get("thumbheight") or info.get("height", 0), mime=info.get("mime", ""), size=info.get("size", 0), credit=credit[:200],
                     licence=licence[:80], free=free, description_url=info.get("descriptionurl", ""))


# ---------------------------------------------------------------------------------------------------------
# Parsoid HTML: references, internal links, categories
# ---------------------------------------------------------------------------------------------------------

_IDENTIFIER_HOSTS = ("search.worldcat.org", "api.semanticscholar.org", "www.worldcat.org")
_DOI = re.compile(r"^https?://(?:dx\.)?doi\.org/(10\.\S+)$", re.I)
_CLASS_KIND = {"journal": "paper", "conference": "paper", "thesis": "paper", "book": "book", "web": "article", "news": "article", "magazine": "article"}


def _title_from_href(href: str) -> str | None:
    """'./Braess%27s_paradox#History' -> "Braess's paradox"; None for other namespaces, anchors and external links."""
    if not href.startswith("./"):
        return None
    title = unquote(href[2:].split("#")[0].split("?")[0]).replace("_", " ").strip()
    if not title or ":" in title:
        return None
    return title


class _Collector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.links: dict[str, int] = {}
        self.categories: list[str] = []
        self.entries: list[dict] = []
        self._in_refs = 0  # depth inside the references <ol>
        self._entry: dict | None = None
        self._skip = 0  # inside <style>
        self._note = 0  # depth inside a hatnote ("For other uses, see..."), whose links are not related concepts
        self._cite_class = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {key: (value or "") for key, value in attrs}
        classes = a.get("class", "").split()
        if tag == "style":
            self._skip += 1
            return
        if tag == "link" and a.get("rel") == "mw:PageProp/Category":
            name = unquote(a.get("href", "")).removeprefix("./Category:").replace("_", " ")
            if name:
                self.categories.append(name)
            return
        if tag == "ol" and "mw-references" in classes:
            self._in_refs += 1
            return
        if self._in_refs:
            if tag == "ol":
                self._in_refs += 1
            elif tag == "li" and self._in_refs == 1 and self._entry is None:
                self._entry = {"text": [], "hrefs": [], "coins": "", "class": ""}
            elif self._entry is not None:
                if tag == "cite":
                    self._entry["class"] = next((c for c in classes if c in _CLASS_KIND), self._entry["class"])
                elif tag == "a" and a.get("href"):
                    self._entry["hrefs"].append((a.get("rel", ""), a["href"]))
                elif tag == "span" and "Z3988" in classes:
                    self._entry["coins"] = a.get("title", "")
            return
        if tag == "div" and (self._note or "hatnote" in classes):
            self._note += 1
        if tag == "a" and a.get("rel") == "mw:WikiLink" and not self._note:
            title = _title_from_href(a.get("href", ""))
            if title:
                self.links[title] = self.links.get(title, 0) + 1

    def handle_endtag(self, tag: str) -> None:
        if tag == "style":
            self._skip = max(0, self._skip - 1)
            return
        if tag == "div" and self._note and not self._in_refs:
            self._note -= 1
        if self._in_refs:
            if tag == "li" and self._in_refs == 1 and self._entry is not None:
                self.entries.append(self._entry)
                self._entry = None
            elif tag == "ol":
                self._in_refs -= 1

    def handle_data(self, data: str) -> None:
        if self._entry is not None and not self._skip:
            self._entry["text"].append(data)


def _citation(entry: dict) -> dict | None:
    text = " ".join("".join(entry["text"]).replace("↑", " ").split())
    doi = isbn = url = None
    for rel, href in entry["hrefs"]:
        match = _DOI.match(href)
        if match and not doi:
            doi = unquote(match.group(1))
        elif "BookSources/" in href and not isbn:
            isbn = re.sub(r"[^0-9Xx]", "", unquote(href.rsplit("BookSources/", 1)[1])).upper() or None
        elif "ExtLink" in rel and not url and href.startswith(("http://", "https://")) and urlsplit(href).hostname not in _IDENTIFIER_HOSTS:
            url = href
    if not (doi or isbn or url):
        return None
    coins = {key: values[0] for key, values in parse_qs(entry["coins"].replace("&amp;", "&")).items()} if entry["coins"] else {}
    title = coins.get("rft.atitle") or coins.get("rft.btitle") or coins.get("rft.title") or coins.get("rft.jtitle") or ""
    if not title:  # a reference with no structured data: use the text up to the first full stop
        title = text.split(". ")[0][:160]
    authors = "; ".join(filter(None, [f"{coins.get('rft.aulast', '')}, {coins.get('rft.aufirst', '')}".strip(", ")] + parse_qs(entry["coins"]).get("rft.au", []))) if coins else ""
    year = (re.search(r"(1[5-9]|20)\d\d", coins.get("rft.date", "")) or re.search(r"\b(1[5-9]|20)\d\d\b", text) or [None])[0]
    kind = _CLASS_KIND.get(entry["class"], "paper" if doi else "book" if isbn else "web")
    return {"title": title[:240], "authors": authors[:160], "year": year or "", "publisher": coins.get("rft.pub", "")[:100], "journal": coins.get("rft.jtitle", "")[:120],
            "doi": doi, "isbn": isbn, "url": url or (f"https://doi.org/{doi}" if doi else None), "kind": kind, "text": text[:300]}


def parse_article(html: str) -> Article:
    collector = _Collector()
    collector.feed(html)
    citations, seen = [], set()
    for entry in collector.entries:
        parsed = _citation(entry)
        if parsed is None:
            continue
        identity = parsed["doi"] or parsed["isbn"] or parsed["url"]
        if identity in seen:
            continue
        seen.add(identity)
        citations.append(parsed)
    # Internal links: most-linked first would favour boilerplate, so keep first-appearance order.
    links = list(collector.links)[:MAX_LINKS]
    return Article(citations=citations[:MAX_CITATIONS], links=links, categories=collector.categories, reference_count=len(collector.entries))
