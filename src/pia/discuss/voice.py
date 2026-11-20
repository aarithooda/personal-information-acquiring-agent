"""Voice input on the server: the vocabulary hint for Whisper and the owner's voice preferences (SPEC 5.11, 6.6).

Nothing here touches audio. The recording itself is handled in the API endpoint, kept in memory and never written to disk.
"""

import sqlite3

from pia.discuss.anchor import Anchor
from pia.discuss.speech import BROWSER_VOICE, DEFAULT_VOICE, VOICES
from pia.store import db

# Whisper reads at most 224 tokens of `prompt`. Rare technical words cost 2 to 3 characters a token, so 560 characters stay under the limit
# even for a prompt made of nothing but them.
PROMPT_MAX_CHARS = 560
TITLE_CHARS = 140
MAX_TOPICS = 8
MAX_CONCEPTS = 12
SETTINGS_KEY = "discussions_settings"

# Review before send is the owner's default for voice: a transcript goes into the composer to be checked, never straight to the model.
SETTING_DEFAULTS = {"speak_default": False, "voice": DEFAULT_VOICE, "auto_send_transcripts": False}
VOICE_CHOICES = (*VOICES, BROWSER_VOICE)  # what Settings may store as the voice


def _clean(text: str, limit: int) -> str:
    return " ".join((text or "").split())[:limit].strip()


def vocabulary_prompt(conn: sqlite3.Connection, discussion_id: int | None) -> str:
    """The text passed as Whisper's `prompt` so that the words of this discussion are recognised: the anchor's title, the anchor's topic names and
    the names of concepts the owner met recently. Whole terms are added in that order until the limit; the prompt is empty when there is nothing."""
    if discussion_id is None:
        return ""
    row = conn.execute("SELECT * FROM discussions WHERE id = ?", (discussion_id,)).fetchone()
    if row is None:
        return ""
    anchor = Anchor.for_discussion(conn, row)
    title = _clean(anchor.title, TITLE_CHARS)
    topics: list[str] = []
    if row["item_id"] is not None:
        topics = [_clean(r["name"], 60) for r in conn.execute(
            "SELECT t.name FROM item_topics it JOIN topics t ON t.id = it.topic_id WHERE it.item_id = ? ORDER BY it.weight DESC, t.name LIMIT ?",
            (row["item_id"], MAX_TOPICS))]
    concepts = [_clean(r["name"], 60) for r in conn.execute(
        """SELECT c.name FROM concepts c JOIN concept_events e ON e.concept_id = c.id AND e.removed_at IS NULL
           WHERE c.hidden = 0 GROUP BY c.id ORDER BY MAX(e.created_at) DESC, c.id DESC LIMIT ?""", (MAX_CONCEPTS,))]
    prompt = f"A spoken question about: {title}." if title else "A spoken question."
    seen = {title.lower()}
    for label, terms in (("Topics", topics), ("Terms", concepts)):
        added: list[str] = []
        for term in terms:
            if not term or term.lower() in seen:
                continue
            if len(f"{prompt} {label}: {', '.join(added + [term])}.") > PROMPT_MAX_CHARS:
                break
            added.append(term)
            seen.add(term.lower())
        if added:
            prompt = f"{prompt} {label}: {', '.join(added)}."
    return prompt[:PROMPT_MAX_CHARS]


def load_settings(conn: sqlite3.Connection) -> dict:
    stored = db.get_setting(conn, SETTINGS_KEY, {}) or {}
    settings = dict(SETTING_DEFAULTS)
    for key, default in SETTING_DEFAULTS.items():
        value = stored.get(key, default)
        settings[key] = value if isinstance(value, type(default)) else default
    if settings["voice"] not in VOICE_CHOICES:  # an unknown voice (an old or damaged value) would only make every spoken piece fail
        settings["voice"] = DEFAULT_VOICE
    return settings


def save_settings(conn: sqlite3.Connection, changes: dict) -> dict:
    settings = load_settings(conn)
    settings.update({key: value for key, value in changes.items() if key in SETTING_DEFAULTS and value is not None})
    db.set_setting(conn, SETTINGS_KEY, settings)
    conn.commit()
    return settings
