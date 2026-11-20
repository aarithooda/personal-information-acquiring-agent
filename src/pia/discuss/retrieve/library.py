"""PIA's own library: the items already collected, found with the same full-text index the Library search uses.

Free, instant and local, so it always runs and runs on the turn's own database connection (not in the thread pool).
Dismissed items are never offered: the owner said they do not want them. The item the discussion started from is not
offered either (it is already the anchor).
"""

import re
import sqlite3

from pia.discuss.retrieve.base import Candidate, clean_text, keywords

NAME = "library"
TEXT_CHARS = 1200  # how much of an item's own text is read to build its excerpt, when it has no brief summary


def _match(query: str, mode: str) -> str | None:
    words = [re.sub(r"[^\w]", "", word) for word in keywords(query, limit=8)]
    words = [word for word in words if len(word) >= 2]
    if not words:
        return None
    return (" AND " if mode == "all" else " OR ").join(f'"{word}"' for word in words)


def search(conn: sqlite3.Connection, query: str, limit: int = 5, *, exclude_item: int | None = None) -> list[Candidate]:
    """Items matching every topic word; if none do, items matching any of them, best match first."""
    for mode in ("all", "any"):
        match = _match(query, mode)
        if match is None:
            return []
        rows = conn.execute(
            """SELECT i.id, i.title, i.url, i.canonical_url, i.source_name, i.published_at, i.author, i.summary, i.content
               FROM items_fts JOIN items i ON i.id = items_fts.rowid
               WHERE items_fts MATCH ? AND i.dismissed_at IS NULL AND i.id != ?
               ORDER BY bm25(items_fts, 8.0, 1.0, 3.0) LIMIT ?""", (match, exclude_item or 0, limit)).fetchall()
        if rows:
            return [Candidate(
                kind=NAME, url=row["url"] or row["canonical_url"], title=clean_text(row["title"], 300), authors=clean_text(row["author"] or "", 160),
                venue=row["source_name"], published=(row["published_at"] or "")[:10], excerpt=clean_text(row["summary"] or row["content"] or "", TEXT_CHARS),
                item_id=row["id"], adapter=NAME) for row in rows]
    return []
