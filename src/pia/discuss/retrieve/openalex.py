"""OpenAlex, the open index of scholarly works.

Anonymous use works but shares one small daily budget per network address, so it answers 429 with `retryAfter`
fairly often (M0 finding 14). That is expected: the adapter skips the turn, never retries, and the orchestrator
remembers the wait. A free key in `OPENALEX_API_KEY` (sent as `api_key`) gives a budget of its own.
"""

import math

from pia.discuss.retrieve.base import AdapterError, Candidate, Context, arxiv_id_from, author_line, clean_text, doi_from, get, json_body

NAME = "openalex"
ENDPOINT = "https://api.openalex.org/works"
# Only what is used: the default answer is about 70 kB per page.
SELECT = "id,doi,title,display_name,publication_year,publication_date,primary_location,authorships,abstract_inverted_index,cited_by_count"
RANK_SPAN = 15.0         # each place down OpenAlex's own order costs 1/15
CITATION_WEIGHT = 0.4    # a work cited 10,000 times gains 0.4, one cited 10 times about 0.1
WIDEN = 3  # ask for this many times the wanted results, then keep the best by relevance and by how much the work is cited


def search(ctx: Context, query: str, limit: int = 5) -> list[Candidate]:
    params = {"search": query, "per-page": limit * WIDEN, "select": SELECT}
    if ctx.key:
        params["api_key"] = ctx.key
    return rerank(parse(json_body(get(ctx, ENDPOINT, params=params))), limit)


def rerank(found: list[Candidate], limit: int) -> list[Candidate]:
    """OpenAlex orders by text relevance, which puts a recent paper that mentions the words above the paper that
    founded the field. Blend its order with how much each work is cited (a log scale, so a handful of citations
    cannot beat a clear relevance lead) and keep the best `limit`."""
    scored = [(1 - position / RANK_SPAN + CITATION_WEIGHT * min(1.0, math.log10(1 + candidate.cited_by) / 4), position, candidate)
              for position, candidate in enumerate(found)]
    return [candidate for _, _, candidate in sorted(scored, key=lambda row: (-row[0], row[1]))[:limit]]


def abstract_from(index: object) -> str:
    """OpenAlex stores an abstract as {word: [positions]}; put the words back in order."""
    if not isinstance(index, dict):
        return ""
    placed: dict[int, str] = {}
    for word, positions in index.items():
        if isinstance(word, str) and isinstance(positions, list):
            for position in positions:
                if isinstance(position, int) and 0 <= position < 20000:
                    placed[position] = word
    return clean_text(" ".join(placed[position] for position in sorted(placed)))


def parse(data: dict) -> list[Candidate]:
    results = data.get("results")
    if not isinstance(results, list):
        raise AdapterError("sent a reply PIA could not read")
    found: list[Candidate] = []
    for work in results:
        if not isinstance(work, dict):
            continue
        title = clean_text(work.get("title") or work.get("display_name"), 300)
        location = work.get("primary_location") if isinstance(work.get("primary_location"), dict) else {}
        doi = doi_from(work.get("doi") or location.get("doi") or "")
        landing = location.get("landing_page_url") or ""
        # A DOI always resolves. Without one, a landing page is used unless it is a bare PDF address (those go stale; one 404 in the M3 check);
        # then the work's own OpenAlex page, which exists for every work in the index.
        page = landing if landing.startswith("http") and not landing.lower().split("?")[0].endswith(".pdf") else str(work.get("id") or "")
        url = f"https://doi.org/{doi}" if doi else page
        if not title or not url.startswith("http"):
            continue
        names = [((entry or {}).get("author") or {}).get("display_name", "") for entry in work.get("authorships") or [] if isinstance(entry, dict)]
        source = location.get("source") if isinstance(location.get("source"), dict) else {}
        year = work.get("publication_year")
        found.append(Candidate(
            kind=NAME, url=url, title=title, authors=author_line(names), venue=clean_text(source.get("display_name"), 160),
            published=str(year) if year else "", excerpt=abstract_from(work.get("abstract_inverted_index")), doi=doi,
            arxiv_id=arxiv_id_from(doi, landing, url), adapter=NAME,
            cited_by=work.get("cited_by_count") if isinstance(work.get("cited_by_count"), int) else 0))
    return found
