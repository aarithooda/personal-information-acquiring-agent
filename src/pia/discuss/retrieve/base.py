"""What every retrieval adapter shares: the candidate a search returns, the errors an adapter may raise, and one
careful way to make an HTTP request.

An adapter never raises anything else to its caller (the orchestrator turns a stray exception into a plain
"could not search" note), and it never retries inside a turn: someone is waiting for the reply, so a busy source is
skipped for this turn and tried again on a later one.
"""

import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime

import httpx

EXCERPT_MAX = 2000  # the most text kept for one source (the text actually given to the model may be shorter)
MAX_AUTHORS = 3
RETRY_AFTER_CAP = 300.0  # never pause a source for longer than this, whatever it asks


class AdapterError(Exception):
    """A search could not be done. The message is shown to the owner in plain words, so it names no URL, key or header."""


class RateLimited(AdapterError):
    """The source said "too many requests" (HTTP 429). `retry_after` is how long it asked us to wait, if it said."""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


@dataclass
class Candidate:
    """One result from one adapter, before it is ranked, de-duplicated and given a number."""

    kind: str                 # library | arxiv | openalex | semantic_scholar | wikipedia | web
    url: str
    title: str
    authors: str = ""
    venue: str = ""
    published: str = ""       # a year or a date, as the source gave it
    excerpt: str = ""
    item_id: int | None = None
    verified: bool = True     # scholarly indexes count as verified: the metadata comes from the index itself
    doi: str = ""             # lower case, no URL prefix
    arxiv_id: str = ""        # no version suffix
    adapter: str = ""
    queries: list[str] = field(default_factory=list)  # which of the turn's queries found it (for ranking by overlap)
    cited_by: int = 0         # how often other works cite it, when the index says (a sign of a foundational paper)


@dataclass
class Context:
    """What an adapter needs from the outside world. Built per turn, so tests can hand it a mock transport and a fake clock."""

    http: httpx.Client
    environ: Mapping[str, str]
    now: datetime
    deadline: float            # time.monotonic() value after which this adapter must stop starting new requests
    timeout: float = 8.0
    key: str | None = None     # the adapter's API key, read from the environment variable named in config
    web_search: object | None = None   # the web adapter only: callable(query) -> [{url, title}], the metered model call
    resolver: object | None = None     # the web adapter only: DNS resolver for page fetches (tests replace it)
    robots: object | None = None       # the web adapter only: a RobotsCache shared across turns
    max_candidates: int = 6            # the web adapter only: the most pages one search may bring to be opened
    mark_failed: object | None = None  # the web adapter only: callable(why) turning the search's usage record into a failure
    dropped: list = field(default_factory=list)  # the web adapter fills in: [{url, why}] for candidates PIA could not open or read

    def remaining(self) -> float:
        return self.deadline - time.monotonic()


STOPWORDS = frozenset(
    "a an and are as at be but by can do does for from how i if in into is it its me my of on or our so than that the their them then there these they this "
    "to up us was we were what when where which who why will with would you your about also any been being both each have has had just more most much not only "
    "other over same some such too very while should could might must shall understand know explain need want like get make see did doing here".split())
# Words that describe the request, not the topic: they would make an AND query match nothing.
GENERIC_WORDS = frozenset(
    "paper papers original originals find look looking search searching research study studies article articles literature reference references source sources "
    "cite citation citations reading read recent latest current currently new work works please show give tell recommend recommended best good key important "
    "foundational seminal introduction overview first".split())
_WORD = re.compile(r"[^\W_][\w'-]*", re.UNICODE)


def keywords(text: str, *, drop_generic: bool = True, limit: int | None = None) -> list[str]:
    """The topic words of a query, lower case, in order, without repeats."""
    seen: list[str] = []
    for word in _WORD.findall(text.lower()):
        word = word.strip("'-")
        if len(word) < 2 or word in STOPWORDS or (drop_generic and word in GENERIC_WORDS) or word in seen:
            continue
        seen.append(word)
    return seen[:limit] if limit else seen


def clean_text(text: object, limit: int = EXCERPT_MAX) -> str:
    """Collapse whitespace, drop markup an index sometimes leaves in an abstract, and cap the length."""
    if not isinstance(text, str):
        return ""
    text = re.sub(r"<[^>]+>", " ", text)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0].rstrip(",;:") + "…"


def author_line(names: list[str]) -> str:
    names = [name.strip() for name in names if isinstance(name, str) and name.strip()]
    if len(names) > MAX_AUTHORS:
        return ", ".join(names[:MAX_AUTHORS]) + " et al."
    return ", ".join(names)


def get(ctx: Context, url: str, *, params: dict | None = None, headers: dict | None = None) -> httpx.Response:
    """One GET, no retries. 429 becomes `RateLimited` (with the wait the source asked for), anything else that fails
    becomes `AdapterError`. The request's timeout is the smaller of the adapter's own and what is left of its deadline."""
    timeout = min(ctx.timeout, ctx.remaining())
    if timeout <= 0.05:
        raise AdapterError("ran out of time")
    try:
        response = ctx.http.get(url, params=params, headers=headers, timeout=timeout)
    except httpx.TimeoutException as exc:
        raise AdapterError("did not answer in time") from exc
    except httpx.HTTPError as exc:
        raise AdapterError("could not be reached") from exc
    if response.status_code == 429:
        raise RateLimited("is busy (too many requests)", _retry_after(response))
    if response.status_code in (401, 403):
        raise AdapterError(f"refused the request (HTTP {response.status_code})")
    if response.status_code >= 400:
        raise AdapterError(f"answered with an error (HTTP {response.status_code})")
    return response


def _retry_after(response: httpx.Response) -> float | None:
    """The wait a 429 asks for: the Retry-After header, else `retryAfter` in the JSON body (OpenAlex)."""
    header = response.headers.get("retry-after", "").strip()
    try:
        return min(RETRY_AFTER_CAP, max(0.0, float(header)))
    except ValueError:
        pass
    try:
        body = response.json()
        value = body.get("retryAfter") if isinstance(body, dict) else None
        return min(RETRY_AFTER_CAP, max(0.0, float(value))) if value is not None else None
    except (ValueError, TypeError):
        return None


def json_body(response: httpx.Response) -> dict:
    try:
        data = response.json()
    except ValueError as exc:
        raise AdapterError("sent a reply PIA could not read") from exc
    if not isinstance(data, dict):
        raise AdapterError("sent a reply PIA could not read")
    return data


_ARXIV_URL = re.compile(r"arxiv\.org/(?:abs|pdf)/([a-z\-]+(?:\.[A-Z]{2})?/\d{7}|\d{4}\.\d{4,5})(?:v\d+)?", re.I)
_ARXIV_DOI = re.compile(r"^10\.48550/arxiv\.(.+?)(?:v\d+)?$", re.I)


def arxiv_id_from(*texts: str) -> str:
    """The arXiv identifier hidden in a URL or an arXiv DOI (10.48550/arXiv.xxxx), without the version. '' if none."""
    for text in texts:
        if not text:
            continue
        found = _ARXIV_DOI.match(text.strip().lower().removeprefix("https://doi.org/")) or _ARXIV_URL.search(text)
        if found:
            return found.group(1).lower() if "/" in found.group(1) else found.group(1)
    return ""


def doi_from(text: str) -> str:
    text = (text or "").strip().lower()
    for prefix in ("https://doi.org/", "http://doi.org/", "https://dx.doi.org/", "doi:"):
        text = text.removeprefix(prefix)
    return text if text.startswith("10.") else ""
