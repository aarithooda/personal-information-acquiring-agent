"""The open web, through Groq's browser_search tool and then PIA's own eyes.

The search tool only nominates pages. Its candidate URLs come from the tool's structured results (never from the
model's prose, which can contain addresses written from memory), and every candidate must then pass PIA's own check
before it can be a source: the page opens through `guarded_get` (public addresses only, robots.txt honoured, 1.5 MB and 6 s
caps), and its readable text is at least 400 characters. A page that cannot be opened (blocked, private, missing, too thin)
is dropped, so a source in a reply is always a page PIA itself read. Its title is the page's own title and its excerpt is
the stretch of about 1,500 characters that best matches the question.

Cost control (owner's rules): one search per turn, never retried; a search that ends with no answer, no usable page or an
error is a failed search, reported in the search line and recorded in the usage table, and the next question may search again
(the daily cap, `[discuss] web_searches_per_day`, is checked by the orchestrator before this adapter is called).
"""

import re
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

from pia.acquire.safefetch import FetchFailed, FetchRefused, guarded_get
from pia.acquire.textextract import extract
from pia.discuss.retrieve.base import AdapterError, Candidate, Context, clean_text, keywords
from pia.llm.client import LLMBadOutput, LLMError

NAME = "web"
MIN_TEXT_CHARS = 400        # a page with less readable text than this cannot support a claim
EXCERPT_CHARS = 1500
PAGE_BYTES = 1_500_000
PAGE_TIMEOUT = 6.0
FETCH_WORKERS = 4


def site_name(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host.removeprefix("www.")


def best_excerpt(text: str, query: str, limit: int = EXCERPT_CHARS) -> str:
    """The stretch of the page, at most `limit` characters made of whole paragraphs where possible, that mentions most of the query's
    topic words (the earliest one when several tie, since pages put what matters first)."""
    paragraphs = [" ".join(part.split()) for part in re.split(r"\n{2,}", text) if part.strip()]
    words = keywords(query)
    best, best_score = [], -1.0
    enough = min(MIN_TEXT_CHARS, limit // 2, sum(len(paragraph) + 1 for paragraph in paragraphs))  # a window near the end of a short page must not be a mere sentence
    for start in range(len(paragraphs)):
        window, size = [], 0
        for paragraph in paragraphs[start:]:
            if window and size + len(paragraph) + 1 > limit:
                break
            window.append(paragraph)
            size += len(paragraph) + 1
        if size < enough and start > 0:
            continue
        joined = " ".join(window).lower()
        score = sum(1 for word in words if word in joined) + 0.001 * len(window)  # a fuller window wins a tie
        if score > best_score:
            best, best_score = window, score
    return clean_text(" ".join(best), limit)


def verify(ctx: Context, url: str, title: str, query: str) -> tuple[Candidate | None, str]:
    """Open one candidate and judge it. Returns (candidate, '') or (None, why it was dropped, in plain words)."""
    try:
        fetched = guarded_get(ctx.http, url, max_bytes=PAGE_BYTES, timeout=min(PAGE_TIMEOUT, max(1.0, ctx.remaining())), resolver=ctx.resolver, robots=ctx.robots)
    except FetchRefused as exc:
        return None, f"not opened ({str(exc)[:80]})"
    except FetchFailed as exc:
        return None, f"could not be reached ({str(exc)[:80]})"
    except Exception:  # noqa: BLE001 - one odd page must not lose the others
        return None, "could not be read"
    page = extract(fetched.text, fetched.url)
    text = page.text.strip()
    if len(text) < MIN_TEXT_CHARS:
        return None, "too little text to rely on"
    return Candidate(kind=NAME, url=fetched.url, title=clean_text(page.title or title, 300) or site_name(fetched.url), venue=site_name(fetched.url),
                     excerpt=best_excerpt(text, query), verified=True, adapter=NAME), ""


def search(ctx: Context, query: str, limit: int = 5) -> list[Candidate]:
    """One web search, then the verification of each page it nominated. Raises AdapterError when the search failed or nothing
    it found could be opened and read (the caller records that as a failed search)."""
    if ctx.web_search is None:
        raise AdapterError("is not available")
    try:
        nominated = ctx.web_search(query)
    except LLMBadOutput as exc:
        raise AdapterError("looked, but the search did not come back with an answer" if "without an answer" in str(exc) else "looked, but found no pages") from exc
    except LLMError as exc:
        raise AdapterError("could not be searched just now (Groq is busy or unreachable)") from exc
    nominated = nominated[: ctx.max_candidates]
    with ThreadPoolExecutor(max_workers=FETCH_WORKERS, thread_name_prefix="discuss-page") as pool:
        outcomes = list(pool.map(lambda page: verify(ctx, page["url"], page.get("title", ""), query), nominated))
    kept: list[Candidate] = []
    dropped: list[dict] = []
    for page, (candidate, why) in zip(nominated, outcomes):
        if candidate is not None and all(candidate.url != other.url for other in kept):
            kept.append(candidate)
        elif candidate is None:
            dropped.append({"url": page["url"][:200], "why": why})
    ctx.dropped = dropped  # reported in the reply's retrieval record
    if not kept:
        if ctx.mark_failed:
            ctx.mark_failed("none of the pages the search named could be opened and read")
        raise AdapterError("found pages, but none could be opened and read")
    return kept[:limit]
