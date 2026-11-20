"""Semantic Scholar's paper search. Implemented but OFF unless an `S2_API_KEY` is set.

M0 finding 15: without a key the shared limit answered 429 on every attempt, and no successful response was ever
seen, so the field list below comes from the documentation, not from observation. The parser is defensive about
every field. It makes one request per turn at most (the orchestrator gives it one query).
"""

from pia.discuss.retrieve.base import AdapterError, Candidate, Context, arxiv_id_from, author_line, clean_text, doi_from, get, json_body

NAME = "semantic_scholar"
ENDPOINT = "https://api.semanticscholar.org/graph/v1/paper/search"
FIELDS = "title,authors,year,venue,abstract,externalIds,url,openAccessPdf"


def search(ctx: Context, query: str, limit: int = 5) -> list[Candidate]:
    headers = {"x-api-key": ctx.key} if ctx.key else None
    return parse(json_body(get(ctx, ENDPOINT, params={"query": query, "limit": limit, "fields": FIELDS}, headers=headers)))


def parse(data: dict) -> list[Candidate]:
    papers = data.get("data")
    if papers is None and data.get("total") == 0:
        return []
    if not isinstance(papers, list):
        raise AdapterError("sent a reply PIA could not read")
    found: list[Candidate] = []
    for paper in papers:
        if not isinstance(paper, dict):
            continue
        title = clean_text(paper.get("title"), 300)
        ids = paper.get("externalIds") if isinstance(paper.get("externalIds"), dict) else {}
        doi, arxiv = doi_from(str(ids.get("DOI") or "")), arxiv_id_from(f"arxiv.org/abs/{ids['ArXiv']}" if ids.get("ArXiv") else "", str(paper.get("url") or ""))
        url = f"https://doi.org/{doi}" if doi else (f"https://arxiv.org/abs/{arxiv}" if arxiv else str(paper.get("url") or ""))
        if not title or not url.startswith("http"):
            continue
        names = [(author or {}).get("name", "") for author in paper.get("authors") or [] if isinstance(author, dict)]
        year = paper.get("year")
        found.append(Candidate(kind=NAME, url=url, title=title, authors=author_line(names), venue=clean_text(paper.get("venue"), 160),
                               published=str(year) if year else "", excerpt=clean_text(paper.get("abstract")), doi=doi, arxiv_id=arxiv, adapter=NAME))
    return found
