"""The anchor: everything known about the thing a discussion started from.

Today that is a PIA item; later a Curiosity Feed entry will provide the same interface (`Anchor`). The anchor is
snapshotted into the discussion row at creation, so a discussion survives the item being deleted or re-titled.
"""

import json
import sqlite3
from dataclasses import dataclass, field

from pia.intel.brief import load_brief

SNAPSHOT_KEYS = ("title", "kind", "url", "source", "published_at", "summary")
MAX_STARTERS = 3
STARTER_CHARS = 90


@dataclass
class Anchor:
    title: str
    kind: str = "article"
    source: str = ""
    url: str = ""
    published_at: str | None = None
    summary: str = ""
    key_points: list[str] = field(default_factory=list)
    why: str = ""
    item_id: int | None = None
    _text: str | None = None  # the full text, loaded lazily (it can be 80,000 characters)

    @classmethod
    def from_item(cls, conn: sqlite3.Connection, item_id: int) -> "Anchor | None":
        row = conn.execute("SELECT id, title, kind, source_name, url, published_at, summary, content FROM items WHERE id = ?", (item_id,)).fetchone()
        if row is None:
            return None
        brief = load_brief(conn, item_id) or {}
        summary = (brief.get("summary") or row["summary"] or "").strip()
        return cls(title=row["title"], kind=row["kind"], source=row["source_name"], url=row["url"], published_at=row["published_at"], summary=summary,
                   key_points=list(brief.get("key_points") or []), why=(brief.get("why") or "").strip(), item_id=item_id)

    @classmethod
    def from_snapshot(cls, snapshot: dict, item_id: int | None = None) -> "Anchor":
        return cls(title=snapshot.get("title", ""), kind=snapshot.get("kind", "article"), source=snapshot.get("source", ""), url=snapshot.get("url", ""),
                   published_at=snapshot.get("published_at"), summary=snapshot.get("summary", ""), item_id=item_id)

    @classmethod
    def for_discussion(cls, conn: sqlite3.Connection, discussion: sqlite3.Row) -> "Anchor":
        """The live item if it still exists (its brief and text are the best grounding), else the stored snapshot."""
        live = cls.from_item(conn, discussion["item_id"]) if discussion["item_id"] is not None else None
        return live or cls.from_snapshot(json.loads(discussion["anchor"]), discussion["item_id"])

    def snapshot(self) -> dict:
        return {key: getattr(self, key) for key in SNAPSHOT_KEYS}

    def text(self, conn: sqlite3.Connection) -> str:
        """The full text PIA holds for the item: the fetched page when there is one, else what the source supplied."""
        if self._text is None:
            self._text = ""
            if self.item_id is not None:
                fetched = conn.execute("SELECT text FROM item_texts WHERE item_id = ? AND ok = 1", (self.item_id,)).fetchone()
                own = conn.execute("SELECT content FROM items WHERE id = ?", (self.item_id,)).fetchone()
                full = ((fetched["text"] if fetched else "") or "").strip()
                supplied = ((own["content"] if own else "") or "").strip()
                self._text = full if len(full) > len(supplied) else supplied
        return self._text

    def suggested_questions(self) -> list[str]:
        """A few ways in, built from the brief with no model call. Shown only before the first message."""
        points = [point.strip().rstrip(".") for point in self.key_points if point.strip()]
        shaped = ('Can you explain "{}"?', 'What is the evidence for "{}"?', 'Where might "{}" fall short?')
        questions = [template.format(_shorten(point)) for template, point in zip(shaped, points[:MAX_STARTERS])]
        if not questions and self.summary:
            questions.append("What is the main idea here, in plain terms?")
        if not questions:
            questions.append(f'What is "{_shorten(self.title)}" about, in plain terms?')
        return questions


def _shorten(text: str) -> str:
    if len(text) <= STARTER_CHARS:
        return text
    cut = text[:STARTER_CHARS].rsplit(" ", 1)[0].rstrip(",;:")
    return cut + "…"
