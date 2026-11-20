"""Wikipedia for background reading. Implemented but OFF by default.

M0 finding 17: with PIA's generic User-Agent both endpoints answered 403 (Wikipedia asks automated clients for a
contact address), and the owner decided not to put any identity or contact URL in a User-Agent. So this adapter adds
no headers of its own and stays disabled in `[discuss.sources]`; a 403 is reported in plain words rather than hidden.
"""

from urllib.parse import quote

from pia.discuss.retrieve.base import AdapterError, Candidate, Context, RateLimited, clean_text, get, json_body, keywords

NAME = "wikipedia"
SEARCH = "https://en.wikipedia.org/w/rest.php/v1/search/page"
SUMMARY = "https://en.wikipedia.org/api/rest_v1/page/summary/"
MAX_PAGES = 3


def search(ctx: Context, query: str, limit: int = MAX_PAGES) -> list[Candidate]:
    text = " ".join(keywords(query)) or query
    pages = json_body(get(ctx, SEARCH, params={"q": text, "limit": min(limit, MAX_PAGES)})).get("pages")
    if not isinstance(pages, list):
        raise AdapterError("sent a reply PIA could not read")
    found: list[Candidate] = []
    for page in pages[:MAX_PAGES]:
        key = page.get("key") if isinstance(page, dict) else None
        if not isinstance(key, str) or not key:
            continue
        try:
            summary = json_body(get(ctx, SUMMARY + quote(key, safe="")))
        except RateLimited:
            raise
        except AdapterError:
            continue  # one page that will not load is not a failed search
        extract = clean_text(summary.get("extract"))
        title = clean_text(summary.get("title") or page.get("title"), 200)
        url = (((summary.get("content_urls") or {}).get("desktop") or {}).get("page")) or f"https://en.wikipedia.org/wiki/{quote(key, safe='')}"
        if title and extract and url.startswith("https://"):
            found.append(Candidate(kind=NAME, url=url, title=title, venue="Wikipedia", published=(summary.get("timestamp") or "")[:10], excerpt=extract, adapter=NAME))
    return found
