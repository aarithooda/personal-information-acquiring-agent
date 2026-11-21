"""From a screened concept to a stored discovery: ground, write, verify, store (docs/curiosity/PLAN.md, 7.4 to 7.7).

State machine, enforced here:

    screened | failed --ground+write+verify--> ready (a discovery exists)
                                            |-> failed       (attempts < 2: retried on a later cycle)
                                            |-> quarantined  (second failure)
                                            |-> rejected     (too few references)
    writing --older than 30 minutes--> screened   (crash recovery: `store.recover_stuck`)

`LLMUnavailable` (network, rate limit, bad key) and `WikipediaError` are about the world, not the concept: the concept goes
back to where it was, no attempt is charged, and an outage is re-raised so the caller can stop the step.
"""

import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import httpx

from pia.acquire.safefetch import FetchFailed, FetchRefused, Resolver, guarded_get
from pia.curiosity import store, verify, write
from pia.curiosity.fields import CuriosityConfig
from pia.curiosity.wikipedia import ImageInfo, Wikipedia, WikipediaError, article_url
from pia.intel.usage import ModelConfig
from pia.llm.client import LLM, LLMBadOutput, LLMUnavailable
from pia.store.db import get_setting

log = logging.getLogger(__name__)

IMAGE_TYPES = ("image/jpeg", "image/png", "image/webp", "image/gif")
IMAGE_EXTENSIONS = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif"}
MAX_IMAGE_BYTES = 1_000_000
WIKIPEDIA_LICENCE = "CC BY-SA 4.0"
GROUNDING_CACHE_DAYS = 30


@dataclass
class GenServices:
    wiki: Wikipedia
    llm: LLM  # a Meter: usage is recorded under the curiosity_* task names
    models: ModelConfig
    config: CuriosityConfig
    http: httpx.Client | None = None  # for the lead image only
    images_dir: Path | None = None  # where cached images are kept; None disables images
    resolver: Resolver | None = None


@dataclass
class GenResult:
    status: str  # ready | failed | quarantined | rejected | skipped
    discovery_id: int | None = None
    reason: str = ""


# ---------- grounding ----------


def ground(conn: sqlite3.Connection, wiki: Wikipedia, concept: dict, now: datetime) -> tuple[write.Grounding, dict]:
    """The article text, citations and link list for a concept, cached by URL. Raises WikipediaError."""
    url = article_url(concept["title"])
    cached = store.get_text(conn, url)
    if cached and cached["ok"] and cached["text"]:
        text, citations, links, revision = cached["text"], cached["citations"], cached["links"], cached["revision"]
        reference_count = len(citations)
        meta = {"reference_count": reference_count, "revision": revision, "cached": True}
    else:
        page = wiki.page_text(concept["title"])
        article = wiki.article(page.title)
        text, citations, links, revision = page.text, article.citations, article.links, str(page.revid or "")
        store.put_text(conn, url, now, ok=True, text=text, citations=citations, links=links, revision=revision)
        conn.commit()
        meta = {"reference_count": article.reference_count, "revision": revision, "cached": False}
    sources = [{"ref": "S1", "title": concept["title"], "kind": "encyclopedia", "publisher": "Wikipedia", "year": "", "url": url, "licence": WIKIPEDIA_LICENCE}]
    for number, citation in enumerate(citations, start=2):
        sources.append({"ref": f"S{number}", "title": citation["title"], "kind": citation["kind"] if citation["kind"] in ("paper", "book", "article", "web") else "web",
                        "publisher": citation.get("publisher") or citation.get("journal", ""), "year": citation.get("year", ""), "authors": citation.get("authors", ""),
                        "url": citation.get("url"), "doi": citation.get("doi"), "isbn": citation.get("isbn")})
    return write.Grounding(title=concept["title"], field=concept["field"], text=write.cap_text(text), sources=sources, links=list(links)), meta


# ---------- the owner's library (further reading, never grounding) ----------

_WORD = re.compile(r"[A-Za-z][A-Za-z']{3,}")


def library_sources(conn: sqlite3.Connection, title: str, limit: int = 2) -> list[dict]:
    """Up to two items PIA already holds whose TITLE matches the concept's. They are 'further reading': the explainer is not written from them."""
    words = [w.lower().replace("'", "") for w in _WORD.findall(re.sub(r"['’]s(?![A-Za-z])", "", title))][:4]
    if not words:
        return []
    match = " AND ".join(f'title : "{w}"' for w in words)
    try:
        rows = conn.execute(
            """SELECT i.id, i.title, i.url, i.source_name, i.published_at FROM items_fts JOIN items i ON i.id = items_fts.rowid
               WHERE items_fts MATCH ? AND i.dismissed_at IS NULL ORDER BY bm25(items_fts, 5.0, 1.0, 2.0) LIMIT ?""", (match, limit * 3)).fetchall()
    except sqlite3.OperationalError:  # a query FTS5 cannot parse is simply no match
        return []
    out = []
    for row in rows:
        lowered = row["title"].lower().replace("'", "")
        if all(w in lowered for w in words):
            out.append({"ref": f"L{len(out) + 1}", "role": "library", "kind": "pia_item", "title": row["title"], "url": row["url"], "publisher": row["source_name"],
                        "year": (row["published_at"] or "")[:4], "item_id": row["id"]})
        if len(out) >= limit:
            break
    return out


# ---------- the lead image ----------


def cache_image(services: GenServices, concept: dict, info: ImageInfo | None) -> dict | None:
    """Fetch a freely licensed raster lead image once, under the guarded fetcher, and keep it. Never raises: no image is fine."""
    if info is None or not info.free or services.images_dir is None or services.http is None or info.mime not in IMAGE_TYPES or not info.url.startswith("https://"):
        return None
    try:
        fetched = guarded_get(services.http, info.url, max_bytes=MAX_IMAGE_BYTES, timeout=20, resolver=services.resolver, accept_types=IMAGE_TYPES)
        if fetched.truncated or not fetched.body:
            return None
        extension = IMAGE_EXTENSIONS.get(fetched.content_type.split(";")[0].strip(), "")
        if not extension:
            return None
        services.images_dir.mkdir(parents=True, exist_ok=True)
        name = f"c{concept['id']}.{extension}"
        (services.images_dir / name).write_bytes(fetched.body)
    except (FetchRefused, FetchFailed, OSError) as exc:
        log.info("no lead image for %s: %s", concept["title"], exc)
        return None
    return {"path": name, "credit": info.credit, "licence": info.licence, "source_url": info.description_url, "width": info.width, "height": info.height}


# ---------- the state machine ----------


def _restore(conn: sqlite3.Connection, concept_id: int, previous: str, now: datetime) -> None:
    store.set_concept_status(conn, concept_id, previous, now)
    conn.commit()


def _fail(conn: sqlite3.Connection, concept_id: int, now: datetime, reason: str) -> GenResult:
    attempts = conn.execute("SELECT attempts FROM cur_concepts WHERE id = ?", (concept_id,)).fetchone()["attempts"] + 1
    status = "quarantined" if attempts >= store.MAX_ATTEMPTS else "failed"
    store.set_concept_status(conn, concept_id, status, now, reason=reason, attempt=True)
    conn.commit()
    return GenResult(status, None, reason)


def cited_refs(explainer: write.Explainer) -> set[str]:
    refs = set(explainer.deeper)
    for section in explainer.sections:
        for block in section.blocks:
            refs.update(block.refs)
    for question in explainer.open_questions:
        refs.update(question.refs)
    return refs


def generate(conn: sqlite3.Connection, concept_id: int, services: GenServices, now: datetime, *, level: int | None = None) -> GenResult:
    """Make one discovery from one screened (or previously failed) concept. Raises LLMUnavailable when the model cannot be reached."""
    concept = store.get_concept(conn, concept_id)
    if concept is None or concept["status"] not in ("screened", "failed"):
        return GenResult("skipped", None, "the concept is not waiting to be written")
    previous = concept["status"]
    store.set_concept_status(conn, concept_id, "writing", now, reason=concept["reason"])
    conn.commit()
    try:
        grounding, meta = ground(conn, services.wiki, concept, now)
    except WikipediaError as exc:
        _restore(conn, concept_id, previous, now)
        return GenResult("skipped", None, f"Wikipedia could not be read: {exc}"[:200])
    badge = concept["quality"].get("badge", "none")
    # The reference floor applies to a fresh fetch: a cached grounding keeps only citations that carry a link, so its count is not the article's.
    # A concept the owner chose through Explore next is not held to the floor: it was asked for by name.
    if badge == "none" and concept["origin"] != "related" and not meta["cached"] and meta["reference_count"] < int(services.config.quality["min_refs"]):
        store.set_concept_status(conn, concept_id, "rejected", now, reason=f"only {meta['reference_count']} references")
        conn.commit()
        return GenResult("rejected", None, f"only {meta['reference_count']} references")

    screen = concept.get("screen") or {}
    angle = screen.get("angle", "idea")
    level = level if level is not None else int(get_setting(conn, "curiosity.start_level", 3))
    model = services.models.model_for("curiosity_write")
    try:
        explainer = write.write_explainer(services.llm, model, list(services.config.fields), grounding, angle=angle, level=level)
        checked = verify.verify(services.llm, services.models.model_for("curiosity_verify"), explainer, grounding)
    except LLMUnavailable:
        _restore(conn, concept_id, previous, now)
        raise
    except LLMBadOutput as exc:
        return _fail(conn, concept_id, now, f"unusable model output: {exc}"[:200])
    if checked.rejected or checked.explainer is None:
        return _fail(conn, concept_id, now, checked.rejected or "verification rejected it")
    explainer = checked.explainer

    image = None
    try:
        image = cache_image(services, concept, services.wiki.lead_image(concept["title"]))
    except WikipediaError:
        pass  # an image is a nicety, never a reason to lose a discovery

    keep = cited_refs(explainer)
    sources = []
    for source in grounding.sources:
        if source["ref"] == "S1":
            sources.append({**source, "role": "grounding", "kind": "encyclopedia"})
        elif source["ref"] in keep:
            sources.append({**source, "role": "deeper"})
    sources.extend(library_sources(conn, concept["title"]))
    data = {
        "title": explainer.title, "hook": explainer.hook, "central_idea": explainer.central_idea,
        "body": {"sections": [s.model_dump() for s in explainer.sections], "open_questions": [q.model_dump() for q in explainer.open_questions], "deeper": explainer.deeper},
        "field": concept["field"], "fields": [f for f in (explainer.fields or screen.get("fields", [])) if f != concept["field"]][:2], "angle": explainer.angle,
        "themes": explainer.themes or screen.get("themes", []), "level": explainer.level, "minutes": write.reading_minutes(explainer),
        "related": [r.model_dump() for r in explainer.related], "image": image,
        "verify": {**checked.stats, "revision": meta["revision"], "reference_count": meta["reference_count"]}, "model": model, "version": f"{write.PROMPT_VERSION}+{verify.PROMPT_VERSION}",
    }
    with conn:
        discovery_id = store.create_discovery(conn, concept_id, data, sources, now)
    return GenResult("ready", discovery_id, "")
