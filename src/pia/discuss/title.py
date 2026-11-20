"""A model-written title for a discussion (SPEC 5.6 step 8).

Written once, after the first complete exchange, and only while the title is still the one taken from the article
(`title_source = 'anchor'`): an owner's title is never replaced, and a model title is never rewritten. Best effort:
any failure leaves the title as it was.
"""

import logging
import re
import sqlite3

from pia.discuss import store
from pia.discuss.prompts import TITLE_SCHEMA, TITLE_SYSTEM
from pia.intel.usage import Meter, ModelConfig
from pia.llm.client import LLMError

log = logging.getLogger(__name__)

TITLE_WORDS = 8
TITLE_CHARS = 80
TASK = "discuss_title"  # the usage record's own task name; the model comes from [tasks] discuss_route
CLIP = 700


def clean_title(raw: object) -> str:
    """The model's title made safe to show: one line, no quotes or closing full stop, at most 8 words. Empty if unusable."""
    if not isinstance(raw, str):
        return ""
    text = " ".join(raw.split()).strip(" \"'“”‘’`*#")
    text = re.sub(r"[.。]+$", "", text)
    words = text.split(" ") if text else []
    text = " ".join(words[:TITLE_WORDS])
    return text[:TITLE_CHARS].rstrip(" ,;:-")


def wanted(conn: sqlite3.Connection, discussion_id: int) -> bool:
    """True right after the first complete exchange of a discussion whose title has not been chosen by anyone."""
    row = store.get(conn, discussion_id)
    if row is None or row["title_source"] != "anchor":
        return False
    replies = conn.execute("SELECT COUNT(*) FROM discussion_messages WHERE discussion_id = ? AND role = 'assistant' AND status = 'complete'", (discussion_id,)).fetchone()[0]
    return replies == 1


def write(conn: sqlite3.Connection, meter: Meter | None, config: ModelConfig, discussion_id: int) -> str | None:
    """Ask for a title and store it. Returns the new title, or None when nothing changed."""
    if meter is None or not wanted(conn, discussion_id):
        return None
    row = store.get(conn, discussion_id)
    first = conn.execute("SELECT content FROM discussion_messages WHERE discussion_id = ? AND role = 'owner' ORDER BY id LIMIT 1", (discussion_id,)).fetchone()
    reply = conn.execute("SELECT content FROM discussion_messages WHERE discussion_id = ? AND role = 'assistant' AND status = 'complete' ORDER BY id LIMIT 1", (discussion_id,)).fetchone()
    if first is None or reply is None:
        return None
    user = (f"<article_title>{store.row_anchor(row).get('title', row['title'])[:200]}</article_title>\n<first_message>{first['content'][:CLIP]}</first_message>\n"
            f"<first_reply>{reply['content'][:CLIP]}</first_reply>")
    try:
        meter.for_task(TASK, 1)
        data = meter.complete_json(model=config.model_for("discuss_route"), system=TITLE_SYSTEM, user=user, schema_name="discussion_title",
                                   schema=TITLE_SCHEMA, max_tokens=300, reasoning_effort="low", retries=0)
    except LLMError as exc:
        log.info("no model title: %s", exc)
        return None
    finally:
        meter.flush(conn)
    title = clean_title(data.get("title") if isinstance(data, dict) else None)
    if not title or not store.set_model_title(conn, discussion_id, title):
        return None
    return title
