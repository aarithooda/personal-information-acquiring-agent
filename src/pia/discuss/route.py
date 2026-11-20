"""The routing decision (SPEC 5.6 step 4): answer from knowledge, or go and find sources first.

A small model (`[tasks] discuss_route`) returns strict JSON; deterministic rules then override it, because a model
should not be trusted to notice "find me the papers". The rules:

* an explicit request for sources, papers, references, citations, reading, the latest or current state, or whether
  something is "still true" forces `retrieve`, whatever the model said (or if it failed);
* a very short pure follow-up ("why?", "go on", "example?") forces `answer` and does not even call the model;
* a router that fails (busy free tier, bad output, no network) means `answer`, never an error: routing is a
  convenience and must not stop a reply. It is called once, with no automatic retry.

Queries are cleaned (at most 3, at most 12 words each) and any query containing a word from the owner's private
terms (`privacy.py`) is dropped rather than sent to a third party.
"""

import logging
import re
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

from pia.discuss import privacy
from pia.discuss.anchor import Anchor
from pia.discuss.prompts import ROUTE_SCHEMA, ROUTE_SYSTEM
from pia.discuss.retrieve.base import GENERIC_WORDS, STOPWORDS, keywords
from pia.intel.usage import Meter, ModelConfig
from pia.llm.client import LLMError

log = logging.getLogger(__name__)

TASK = "discuss_route"
ROUTING_STATUS_AFTER = 0.4  # seconds: "routing" is only shown if the router is slower than this
MAX_QUERIES = 3
MAX_QUERY_WORDS = 12
RECENT_MESSAGES = 4
CLIP = 300
SHORT_FOLLOWUP_WORDS = 6  # "under 6 words"

# An explicit ask for literature or for what is current. "sources" in the plural and "a source for" count; the bare
# word "source" does not ("open source" is not a request). "paper" in the singular does not either: "explain this
# paper's argument" is about the article, not a request for more reading.
# What is said when a question is about the present state of things: it needs the open web (SPEC M4), not only the literature.
_CURRENT = (r"latest|currently|still true|still (?:an )?(?:open|unsolved|unresolved|valid|accurate|believed)|recent(?:ly)?|state of the art|"
            r"nowadays|these days|at the moment|up to date|up-to-date|as of (?:now|today|20\d\d)|breaking news|in the news|new results?|"
            r"new developments?|any progress|has anyone since|still (?:being )?(?:debated|disputed|contested|argued about|unknown|uncertain)|"
            r"(?:has|have|had) (?:\w+ ){0,3}?been (?:settled|resolved|solved|proved|proven|disproved|confirmed|ruled out|replicated|observed|detected)")
RETRIEVE_WORDS = re.compile(
    r"\b(sources|a source (?:for|on|of)|primary sources?|papers|references|citations?|cite|reading|read more|bibliography|literature|"
    r"original (?:paper|work|source|result|proof)s?|"
    # asked for as research (M10 quality check: "find research on X" was answered from memory when the router was busy)
    r"(?:find|show|give|point|get)[^.?!]{0,30}?(?:research|studies)|research (?:on|into|about)|what does the (?:research|literature|evidence) say|studies (?:on|of|about)|" + _CURRENT + r")\b", re.I)
CURRENT_WORDS = re.compile(r"\b(" + _CURRENT + r")\b", re.I)
# A message this short that only pushes the conversation on. Matched whole, so "why is the sky blue" is not one.
FOLLOWUP = re.compile(
    r"^(why|why so|how so|how|really|go on|go ahead|continue|keep going|and then|and\?|so\?|what next|what else|more|say more|tell me more|"
    r"elaborate|explain|explain more|explain that|explain further|an example|example|for example|e\.g\.|give an example|give me an example|"
    r"such as|what do you mean|meaning|how come|ok|okay|thanks|thank you|got it|i see|makes sense|interesting|and|then|so|yes|no|"
    r"sure|why not|is that right|are you sure|can you simplify|simpler|simplify|in simpler terms|more simply|slower|go slower)$", re.I)
POINTS_AT_ARTICLE = re.compile(r"\b(this|that|these|those|it|its|here|the article|the paper|the post)\b", re.I)
EXPLICIT_REF = re.compile(r"\[(\d{1,3})\]|\b(?:source|paper|reference|ref)s?\s+#?(\d{1,3})\b", re.I)


@dataclass
class Route:
    action: str = "answer"                     # answer | retrieve
    needs: list[str] = field(default_factory=list)
    queries: list[str] = field(default_factory=list)
    refers: list[int] = field(default_factory=list)   # ordinals of existing sources the owner means
    reason: str = ""
    overridden: str = ""                       # which rule decided, if one did: "retrieve-words", "short-follow-up", ""
    error: str = ""                            # why the model's answer was not used
    dropped_queries: int = 0                   # queries removed because they held a private term

    def record(self) -> dict:
        """What is kept in the reply's `retrieval` JSON (it is evidence for how a turn was decided)."""
        return {"action": self.action, "needs": self.needs, "queries": self.queries, "refers": self.refers, "reason": self.reason[:200],
                "rule": self.overridden or None, "router_error": self.error or None, "queries_dropped_private": self.dropped_queries}


def words_in(text: str) -> int:
    return len(re.findall(r"[\w'-]+", text))


def explicit_references(text: str, ordinals: set[int]) -> list[int]:
    """Source numbers the owner wrote: "[3]", "source 3", "paper 2". Only numbers that exist."""
    found: list[int] = []
    for match in EXPLICIT_REF.finditer(text):
        number = int(match.group(1) or match.group(2))
        if number in ordinals and number not in found:
            found.append(number)
    return found


def forced_decision(text: str) -> str:
    """'retrieve', 'answer' or '' (let the model decide): the deterministic rules."""
    if RETRIEVE_WORDS.search(text):
        return "retrieve"
    stripped = text.strip().strip("?!. ").lower()
    if words_in(text) < SHORT_FOLLOWUP_WORDS and (words_in(text) <= 1 or FOLLOWUP.match(stripped)):
        return "answer"
    return ""


def fallback_queries(text: str, anchor_title: str) -> list[str]:
    """Search words from the owner's own message (no model) when the router gave none: the topic nouns, and the
    article's title words when the message is too thin to search for on its own."""
    mine = [word for word in keywords(text) if word not in STOPWORDS and word not in GENERIC_WORDS][:8]
    if len(mine) < 3 or POINTS_AT_ARTICLE.search(text):  # "this conjecture", "on this": the topic is the article's
        mine = (mine + [word for word in keywords(anchor_title) if word not in mine])[:8]
    return [" ".join(mine)] if mine else []


REQUEST_WORDS = frozenset({"paper", "papers", "original", "originals", "foundational", "seminal"})  # describe the request, not the topic


def clean_queries(raw: object, private: tuple[str, ...]) -> tuple[list[str], int]:
    """At most 3 distinct queries of at most 12 words, none containing a private term. Returns (queries, how many were dropped)."""
    if not isinstance(raw, list):
        return [], 0
    queries: list[str] = []
    dropped = 0
    for item in raw:
        if not isinstance(item, str):
            continue
        words = item.replace("\n", " ").split()[:MAX_QUERY_WORDS]
        topic = [word for word in words if word.lower().strip(".,;:?!") not in REQUEST_WORDS]
        text = " ".join(topic or words).strip(" .?!\"'")  # words that only describe the request are dropped when something is left
        if not text or text.lower() in (query.lower() for query in queries):
            continue
        if privacy.has_private_term(text, private):
            dropped += 1
            continue
        queries.append(text)
    return queries[:MAX_QUERIES], dropped


def _user_message(conn: sqlite3.Connection, discussion: sqlite3.Row, owner_message: sqlite3.Row, sources: list[sqlite3.Row]) -> str:
    anchor = Anchor.for_discussion(conn, discussion)
    recent = conn.execute(
        "SELECT role, content FROM discussion_messages WHERE discussion_id = ? AND id < ? AND status != 'failed' AND content != '' ORDER BY id DESC LIMIT ?",
        (discussion["id"], owner_message["id"], RECENT_MESSAGES)).fetchall()
    lines = [f"{'Student' if row['role'] == 'owner' else 'PIA'}: {row['content'][:CLIP]}" for row in reversed(recent)]
    listed = "\n".join(f"[{row['ordinal']}] {row['title'][:120]}" for row in sources) or "(none yet)"
    return (f"<article>\nTitle: {anchor.title[:200]}\nSummary: {anchor.summary[:400]}\n</article>\n<sources_so_far>\n{listed}\n</sources_so_far>\n"
            f"<recent_messages>\n{chr(10).join(lines) or '(none)'}\n</recent_messages>\n<new_message>\n{owner_message['content'][:800]}\n</new_message>")


def decide(conn: sqlite3.Connection, meter: Meter | None, config: ModelConfig, discussion: sqlite3.Row, owner_message: sqlite3.Row, *,
           on_slow: Callable[[], None] | None = None, private: tuple[str, ...] | None = None) -> Route:
    """The routing decision for one owner message. `on_slow` is called once (from a timer thread) if the model takes
    longer than 400 ms, so the page can say what is happening; it is never called after `decide` returns."""
    text = owner_message["content"]
    sources = conn.execute("SELECT ordinal, title FROM discussion_sources WHERE discussion_id = ? ORDER BY ordinal", (discussion["id"],)).fetchall()
    ordinals = {row["ordinal"] for row in sources}
    private = privacy.private_terms() if private is None else private
    forced = forced_decision(text)
    route = Route(refers=explicit_references(text, ordinals))
    if forced == "answer":
        route.overridden = "short-follow-up"
        return route

    model_output: dict | None = None
    if meter is not None:
        model_output = _ask_model(conn, meter, config, discussion, owner_message, sources, route, on_slow)
    if model_output:
        route.reason = str(model_output.get("reason") or "")[:200]
        if model_output.get("action") == "retrieve":
            route.action = "retrieve"
        route.needs = [need for need in model_output.get("needs") or [] if need in ("library", "papers", "background", "current")]
        route.queries, route.dropped_queries = clean_queries(model_output.get("queries"), private)
        for number in model_output.get("refers_to_sources") or []:
            if isinstance(number, int) and number in ordinals and number not in route.refers:
                route.refers.append(number)

    if forced == "retrieve" and route.action != "retrieve":
        route.action, route.overridden = "retrieve", "retrieve-words"
    if route.action == "retrieve":
        if not route.needs:
            route.needs = ["current"] if CURRENT_WORDS.search(text) else ["papers"]
        elif CURRENT_WORDS.search(text) and "current" not in route.needs:  # "what are the latest papers on X": the web is worth checking too
            route.needs.append("current")
        if not route.queries:
            fallback, dropped = clean_queries(fallback_queries(text, Anchor.for_discussion(conn, discussion).title), private)
            route.queries, route.dropped_queries = fallback, route.dropped_queries + dropped
        if not route.queries:  # nothing safe to search for: answer from knowledge
            route.action, route.reason = "answer", route.reason or "no safe search query"
    return route


def _ask_model(conn, meter: Meter, config: ModelConfig, discussion, owner_message, sources, route: Route, on_slow) -> dict | None:
    """One call, no retries (a busy free tier means 'answer directly', not a wait). Returns the JSON object or None."""
    finished = threading.Event()
    lock = threading.Lock()
    timer = None
    if on_slow is not None:
        def slow() -> None:
            with lock:
                if not finished.is_set():
                    on_slow()
        timer = threading.Timer(ROUTING_STATUS_AFTER, slow)
        timer.daemon = True
        timer.start()
    try:
        meter.for_task(TASK, 1)
        data = meter.complete_json(model=config.model_for("discuss_route"), system=ROUTE_SYSTEM, user=_user_message(conn, discussion, owner_message, sources),
                                   schema_name="discussion_route", schema=ROUTE_SCHEMA, max_tokens=400, reasoning_effort="low", retries=0)
        return data if isinstance(data, dict) else None
    except LLMError as exc:
        route.error = exc.__class__.__name__
        log.info("router failed, answering directly: %s", exc)
        return None
    except Exception:  # noqa: BLE001 - routing only ever helps; whatever went wrong, the reply is still written
        route.error = "unexpected"
        log.exception("router failed unexpectedly, answering directly")
        return None
    finally:
        with lock:
            finished.set()
        if timer is not None:
            timer.cancel()
        try:
            meter.flush(conn)
        except sqlite3.Error:
            log.exception("could not record routing usage")
