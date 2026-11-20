"""Build what one turn sends to the model, within the token budget.

Layout (SPEC 5.5, milestones 1 to 3): the system prompt; the article block (title, kind, source, date, summary,
key points, then as much of the text as fits); the rolling summary of earlier messages (`discussions.summary`, see
summary.py); the sources; the messages after the summary's reach, newest first until their share is used; the owner's
new message.

Sources come after the summary and before the article's text: a turn that went to find sources must not lose them to
the body of the article. New sources, and earlier ones the owner pointed at, carry their text (cut to the share they
are given); other earlier sources are listed by number and title only. **Only a source shown with its text can be
cited** (`Context.provided`, see citations.py and SPEC build note M3).

Tokens are estimated as characters / 3.6 (no tokenizer dependency). The system prompt, the article's title and
summary and the owner's new message are never dropped; older messages go first, then the article's text, then the
least relevant sources.
"""

import re
import sqlite3
from dataclasses import dataclass, field

from pia.discuss import learning, store
from pia.discuss.anchor import Anchor
from pia.discuss.prompts import DISCUSS_SYSTEM, INTERRUPTED_MARK, LENGTH_REMINDER, NO_SOURCES_NOTE, SOURCES_EARLIER, SOURCES_INTRO, SOURCES_REMINDER, SUMMARY_FRAME
from pia.intel.usage import CHARS_PER_TOKEN, estimate_tokens

LEARNER_OVERHEAD_TOKENS = 12  # the tags around the learner slice
SUMMARY_OVERHEAD_TOKENS = 40  # the frame around the summary, counted so the budget holds
MIN_HISTORY_TOKENS = 120  # always try to keep at least the latest reply, shortened, when there is room for that much
ELLIPSIS = " […]"
SOURCES_OVERHEAD_TOKENS = 70   # the intro and the delimiters around the sources
SOURCE_META_TOKENS = 14        # the number, kind and punctuation around one source's details
MIN_EXCERPT_CHARS = 300        # a shorter excerpt cannot support a claim, so a source that cannot get this much is not shown
MAX_EXCERPT_CHARS = 2000
EARLIER_LISTED = 15            # the most earlier sources named by title
NO_ABSTRACT = "(no abstract is available: only the title, authors and year are known, so cite this only for those)"
# Source text must not be able to close its own block or open another one.
_DELIMITER = re.compile(r"</?\s*(?:source_text|sources|article|earlier_conversation)[^>]*>", re.I)
KIND_NAMES = {"library": "article from the student's own PIA library", "arxiv": "paper on arXiv", "openalex": "scholarly work (OpenAlex)",
              "semantic_scholar": "paper (Semantic Scholar)", "wikipedia": "Wikipedia article", "web": "web page"}


@dataclass
class Context:
    messages: list[dict]
    input_tokens: int  # estimated
    dropped_messages: int
    text_chars: int  # how much of the article's own text is included
    summary_chars: int = 0  # how much of the rolling summary is included
    provided: list[int] = field(default_factory=list)  # ordinals of the sources whose text the model was shown this turn
    not_shown: list[int] = field(default_factory=list)  # sources meant to be shown that did not fit the budget
    source_tokens: int = 0
    learner: list[dict] = field(default_factory=list)  # concepts in the learner slice this turn, as [{id, level}]
    learner_text: str = ""


def _clip(text: str, tokens: int) -> str:
    limit = max(0, int(tokens * CHARS_PER_TOKEN))
    return text if len(text) <= limit else text[:limit].rstrip() + ELLIPSIS


def _clip_chars(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(",;:") + ELLIPSIS


def _article_core(anchor: Anchor, cap_tokens: int) -> str:
    lines = [f"Title: {anchor.title}", f"Kind: {anchor.kind}"]
    if anchor.source:
        lines.append(f"Source: {anchor.source}")
    if anchor.published_at:
        lines.append(f"Published: {anchor.published_at[:10]}")
    if anchor.summary:
        lines.append(f"Summary: {anchor.summary}")
    if anchor.key_points:
        lines.append("Key points:\n" + "\n".join(f"- {point}" for point in anchor.key_points))
    return _clip("\n".join(lines), cap_tokens)


def _plain(text: str) -> str:
    """Source text with anything that looks like one of our delimiters made inert."""
    return _DELIMITER.sub(lambda match: match.group(0).replace("<", "‹").replace(">", "›"), text)


def _label(row: sqlite3.Row) -> str:
    year = (row["published"] or "")[:4]
    return ", ".join(part for part in (row["authors"], row["venue"], year) if part)


def _header(row: sqlite3.Row) -> str:
    kind = KIND_NAMES.get(row["kind"], row["kind"])
    return f"[{row['ordinal']}] {kind}: {_plain(row['title'])} ({_plain(_label(row))}) {row['url']}"


def _sources_block(conn: sqlite3.Connection, discussion_id: int, retrieved: list[int], referred: list[int], cap_tokens: int) -> tuple[str, list[int], list[int]]:
    """The sources section of the system message, and the ordinals (shown with text, wanted but dropped for room).
    Shown with text, in this order: the sources found this turn, ones the owner pointed at, and any earlier ones the
    model has never been shown (a turn that failed before it could write). Everything else is listed by number and title."""
    rows = {row["ordinal"]: row for row in store.sources(conn, discussion_id)}
    if not rows:
        return "", [], []
    seen = store.provided_ordinals(conn, discussion_id)
    wanted: list[int] = []
    for ordinal in [*retrieved, *referred, *sorted(set(rows) - seen)]:
        if ordinal in rows and ordinal not in wanted:
            wanted.append(ordinal)
    earlier = [rows[ordinal] for ordinal in sorted(rows, reverse=True) if ordinal not in wanted][:EARLIER_LISTED]
    earlier.reverse()
    earlier_lines = [f"[{row['ordinal']}] {_plain(row['title'])} ({_plain(_label(row))})" for row in earlier]
    room = cap_tokens - SOURCES_OVERHEAD_TOKENS - sum(estimate_tokens(line) for line in earlier_lines)
    shown = list(wanted)
    chars = MAX_EXCERPT_CHARS
    while shown:
        meta = sum(estimate_tokens(_header(rows[ordinal])) + SOURCE_META_TOKENS for ordinal in shown)
        chars = min(MAX_EXCERPT_CHARS, int((room - meta) / len(shown) * CHARS_PER_TOKEN))
        if chars >= MIN_EXCERPT_CHARS:
            break
        shown.pop()  # too many for the room: the last (least relevant) goes, rather than every excerpt becoming useless
    parts: list[str] = []
    for ordinal in shown:
        row = rows[ordinal]
        excerpt = _plain((row["excerpt"] or "").strip())
        parts.append(f"{_header(row)}\n<source_text>{_clip_chars(excerpt, chars) if excerpt else NO_ABSTRACT}</source_text>")
    if earlier_lines:
        parts.append(SOURCES_EARLIER + "\n" + "\n".join(earlier_lines))
    if not parts:
        return "", [], [ordinal for ordinal in wanted]
    block = "<sources>\n" + SOURCES_INTRO + "\n\n" + "\n\n".join(parts) + "\n</sources>"
    return block, shown, [ordinal for ordinal in wanted if ordinal not in shown]


def build(conn: sqlite3.Connection, discussion: sqlite3.Row, owner_message: sqlite3.Row, discuss: dict, *, scale: float = 1.0,
          retrieved: list[int] | None = None, referred: list[int] | None = None, search_note: str = "", web_note: str = "") -> Context:
    """`scale` below 1 shrinks every share, for retrying after the provider said a request was too large (HTTP 413).
    `retrieved` are the ordinals of sources found for this message, `referred` those the owner pointed at; `search_note`
    says in words that a search found nothing or failed (used only when no source text is shown)."""
    budget = int(int(discuss["input_token_budget"]) * scale)
    anchor_cap = max(200, int(int(discuss["anchor_tokens"]) * scale))
    recent_cap = max(MIN_HISTORY_TOKENS, int(int(discuss["recent_messages_tokens"]) * scale))
    anchor = Anchor.for_discussion(conn, discussion)

    system_tokens = estimate_tokens(DISCUSS_SYSTEM) + estimate_tokens(LENGTH_REMINDER) + estimate_tokens(NO_SOURCES_NOTE) + (estimate_tokens(SOURCES_REMINDER) if retrieved or search_note or web_note else 0) + estimate_tokens(web_note)
    new_tokens = estimate_tokens(owner_message["content"])
    core = _article_core(anchor, anchor_cap)
    core_tokens = estimate_tokens(core)
    spare = max(0, budget - system_tokens - new_tokens - core_tokens - 40)  # 40: role and delimiter overhead

    # What PIA has observed about the student's familiarity (SPEC 5.8): a short slice, taken before the shares that give way first,
    # so it is the last thing to go. Empty while learning is paused, and never names a concept the owner removed.
    recent_text = " ".join([owner_message["content"], *(row[0] for row in conn.execute(
        "SELECT content FROM discussion_messages WHERE discussion_id = ? AND id < ? AND status != 'failed' ORDER BY id DESC LIMIT 3", (discussion["id"], owner_message["id"])))])
    learner_room = max(0, min(int(int(discuss.get("learner_tokens", 250)) * scale), spare - MIN_HISTORY_TOKENS - LEARNER_OVERHEAD_TOKENS))
    learner_text, learner = learning.slice_for(conn, discussion, recent_text, learner_room)
    if learner_text:
        spare -= estimate_tokens(learner_text) + LEARNER_OVERHEAD_TOKENS

    # The summary of earlier messages comes before the article's own text: it is what keeps the owner's earlier
    # positions and corrections in reach, so the text of the article gives way to it, never the other way round.
    summary = (discussion["summary"] or "").strip()
    summary_room = max(0, min(int(int(discuss.get("summary_tokens", 450)) * scale), spare - MIN_HISTORY_TOKENS - SUMMARY_OVERHEAD_TOKENS))
    summary = _clip(summary, summary_room) if summary and summary_room > 40 else ""
    if summary:
        spare -= estimate_tokens(summary) + SUMMARY_OVERHEAD_TOKENS

    # Sources next: they are why a retrieving turn went looking, so the article's text gives way before they do.
    sources_cap = max(0, min(int(int(discuss.get("sources_tokens", 1000)) * scale), spare - MIN_HISTORY_TOKENS))
    sources_block, provided, not_shown = _sources_block(conn, discussion["id"], list(retrieved or []), list(referred or []), sources_cap)
    source_tokens = estimate_tokens(sources_block) if sources_block else 0
    spare -= source_tokens

    # The article's own text takes what its share allows, but leaves room for the latest reply.
    text_room = max(0, min(anchor_cap - core_tokens, spare - MIN_HISTORY_TOKENS))
    text = _clip(anchor.text(conn).strip(), text_room) if text_room > 60 else ""
    spare -= estimate_tokens(text) if text else 0

    history_room = min(recent_cap, spare)
    prior = [row for row in conn.execute(
        "SELECT * FROM discussion_messages WHERE discussion_id = ? AND id < ? AND id > ? AND status != 'failed' AND content != '' ORDER BY id DESC",
        (discussion["id"], owner_message["id"], discussion["summary_upto"] if summary else 0))]
    kept: list[dict] = []
    used = 0
    for row in prior:  # newest first
        content = row["content"] + (INTERRUPTED_MARK if row["status"] == "interrupted" else "")
        cost = estimate_tokens(content) + 4
        if used + cost > history_room:
            room = history_room - used
            if not kept and room >= MIN_HISTORY_TOKENS:  # nothing fits whole: keep the latest message, shortened
                kept.append({"role": "user" if row["role"] == "owner" else "assistant", "content": _clip(content, room - 4)})
                used = history_room
            break
        kept.append({"role": "user" if row["role"] == "owner" else "assistant", "content": content})
        used += cost
    kept.reverse()

    article = f"<article>\n{core}\n"
    if text:
        article += f"\nText of the article (it may be only the beginning):\n{text}\n"
    article += "</article>"
    earlier = f"\n\n<earlier_conversation>\n{SUMMARY_FRAME}\n{summary}\n</earlier_conversation>" if summary else ""
    tail = sources_block or NO_SOURCES_NOTE
    if search_note and not provided:
        tail = f"{tail}\n\n{search_note}" if sources_block else search_note
    if web_note:  # the open web could not be checked: said whatever else was found, so the reply cannot pass the gap over
        tail = f"{tail}\n\n{web_note}"
    observed = f"\n\n<learner_context>\n{learner_text}\n</learner_context>" if learner_text else ""
    system = f"{DISCUSS_SYSTEM}\n\n{article}{observed}{earlier}\n\n{tail}"
    # On a turn that searched, the rule about naming works is repeated right before the question, where a model attends to it most.
    reminder = [{"role": "system", "content": SOURCES_REMINDER}] if (retrieved or search_note or web_note) else []
    reminder.append({"role": "system", "content": LENGTH_REMINDER})  # last before the message: the model weighs what it reads last, and v2's length advice in the opening was often ignored
    messages = [{"role": "system", "content": system}, *kept, *reminder, {"role": "user", "content": owner_message["content"]}]
    return Context(messages=messages, input_tokens=sum(estimate_tokens(m["content"]) + 4 for m in messages),
                   dropped_messages=len(prior) - len(kept), text_chars=len(text), summary_chars=len(summary), provided=provided, not_shown=not_shown,
                   source_tokens=source_tokens, learner=learner, learner_text=learner_text)
