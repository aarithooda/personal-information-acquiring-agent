"""The citation support check (SPEC: "Architect decision after M3 review").

A source that exists, and was shown to the model, is not proof that it says what the sentence citing it claims. After a reply
that cites sources is complete, one strict-JSON model call (`[tasks] discuss_verify`, temperature 0, no retries) reads each
cited sentence together with the text PIA holds for the sources it cites, and judges every (sentence, source) pair:

* `supported`: kept as it is;
* `partial`: kept, but flagged; the page shows the marker muted, with "partly supported" in its accessible name;
* `unsupported`: the marker is removed from the saved text (the sentence stays, uncited).

The verdicts are stored in the reply's `retrieval.verification`. If the check cannot run or does not answer for a pair (busy free
tier, bad output, no budget), the citations are kept and marked "not checked": they are never treated as verified.

Markers are numbered in the order they appear in the saved text (0, 1, 2, ...), counting every `[n]` / `[n, m]` whose numbers are
all sources of the discussion. The page counts them the same way (`splitCitations` in sources.js), which is how it knows which
one is partial; a marker with two numbers is two pairs, `[marker, source]`.
"""

import logging
import re
import sqlite3
from dataclasses import dataclass, field

from pia.discuss import context, store
from pia.discuss.prompts import VERIFY_SCHEMA, VERIFY_SYSTEM, VERIFY_VERSION
from pia.intel.usage import Meter, ModelConfig
from pia.llm.client import LLMError

log = logging.getLogger(__name__)

TASK = "discuss_verify"
MAX_PAIRS = 24          # more pairs than this are not sent; the rest stay "not checked"
CLAIM_CHARS = 400
BASE_TOKENS = 700       # room for the model to think before it answers (found in the M4 live check: 120 tokens was cut off)
MAX_REPLY_TOKENS = 2400
PER_PAIR_TOKENS = 60    # the verdicts need about this much per pair; the model also spends tokens thinking, and a cut-off answer is a failed check
_MARKER = re.compile(r"([ \t]?)\[(\d{1,3}(?:\s*,\s*\d{1,3})*)\]")   # same pattern as the page's, plus the space before it
_BOUNDARY = re.compile(r"(?<=[.!?])\s+|\n+")
_ONLY_MARKS = re.compile(r"^[\s.,;:!?)\]]*$")


@dataclass
class Checked:
    text: str                                   # the saved text: unsupported markers removed
    cited: list[int]                            # sources still cited, in order of first appearance
    verification: dict = field(default_factory=dict)


def _numbers(raw: str) -> list[int]:
    return [int(part) for part in re.split(r"\s*,\s*", raw.strip())]


_ABBREVIATIONS = {"dr.", "mr.", "mrs.", "ms.", "prof.", "st.", "vs.", "e.g.", "i.e.", "al.", "fig.", "no.", "cf.", "approx.", "ca."}
_INITIAL = re.compile(r"^[A-Z]\.$")


def _after_abbreviation(text: str, end: int) -> bool:
    """Whether the full stop that ends at `end` closes an initial or a common abbreviation rather than a sentence."""
    if end == 0 or text[end - 1] != ".":
        return False
    word = text[:end].split()[-1].lstrip("([*_\"'") if text[:end].split() else ""
    return bool(_INITIAL.match(word)) or word.lower() in _ABBREVIATIONS


def _sentence_spans(text: str) -> list[tuple[int, int]]:
    """Spans (start, end) of the sentences in `text`. A span that holds nothing but the marker and punctuation that follow a full
    stop ("... end. [3]") is joined to the sentence before it."""
    spans: list[tuple[int, int]] = []
    start = 0
    for boundary in _BOUNDARY.finditer(text):
        if _after_abbreviation(text, boundary.start()):
            continue  # "Edward V. Frenkel", "Dr. Hawking", "et al. argued": not the end of a sentence (found in the M10 quality check)
        if boundary.start() > start:
            spans.append((start, boundary.start()))
        start = boundary.end()
    if start < len(text):
        spans.append((start, len(text)))
    merged: list[tuple[int, int]] = []
    for begin, end in spans:
        leftover = _MARKER.sub("", text[begin:end])
        if merged and _ONLY_MARKS.match(leftover) and "[" in text[begin:end]:
            merged[-1] = (merged[-1][0], end)
        else:
            merged.append((begin, end))
    return merged


def _claim_text(text: str, span: tuple[int, int]) -> str:
    sentence = _MARKER.sub("", text[span[0]:span[1]])
    return " ".join(sentence.split())[:CLAIM_CHARS]


def not_checked(reason: str, cited: list[int], text: str, *, detail: str = "") -> Checked:
    """Everything kept, nothing judged. `reason` is a short code ('failed', 'stopped', 'budget'), `detail` a short plain note."""
    return Checked(text, cited, {"checked": False, "reason": reason, **({"detail": detail[:200]} if detail else {})})


def check(conn: sqlite3.Connection, meter: Meter | None, config: ModelConfig, discussion_id: int, text: str, cited: list[int]) -> Checked:
    """Judge every (sentence, source) pair of `text` and apply the verdicts. Never raises: whatever goes wrong, the result is the
    text unchanged and marked not checked."""
    if not cited:
        return Checked(text, cited, {})
    if meter is None:
        return not_checked("failed", cited, text, detail="no model")
    try:
        return _check(conn, meter, config, discussion_id, text, cited)
    except LLMError as exc:
        log.info("citation check failed: %s", exc)
        return not_checked("failed", cited, text, detail=exc.__class__.__name__)
    except Exception:  # noqa: BLE001 - a missing check must never lose the reply
        log.exception("citation check failed unexpectedly")
        return not_checked("failed", cited, text, detail="unexpected")


def _check(conn, meter: Meter, config: ModelConfig, discussion_id: int, text: str, cited: list[int]) -> Checked:
    rows = {row["ordinal"]: row for row in store.sources(conn, discussion_id)}
    occurrences = [(m, _numbers(m.group(2))) for m in _MARKER.finditer(text)]
    occurrences = [(m, numbers) for m, numbers in occurrences if all(number in rows for number in numbers)]
    spans = _sentence_spans(text)

    def span_index(position: int) -> int:
        return next((index for index, (begin, end) in enumerate(spans) if begin <= position < end or position == end), len(spans) - 1)

    claims: dict[int, set[int]] = {}      # sentence index -> the sources it cites
    for marker, numbers in occurrences:
        claims.setdefault(span_index(marker.start(2)), set()).update(numbers)
    order = sorted(claims)
    claim_number = {index: place for place, index in enumerate(order, start=1)}
    pairs = [(claim_number[index], source) for index in order for source in sorted(claims[index])]
    if not pairs:
        return Checked(text, cited, {})
    sent, skipped = pairs[:MAX_PAIRS], pairs[MAX_PAIRS:]

    used = sorted({source for _, source in sent})
    chars = int(config.discuss.get("verify_excerpt_chars", 1200))
    source_block = "\n\n".join(_source_entry(rows[number], chars) for number in used)
    claim_block = "\n".join(f"{claim_number[index]}. {_claim_text(text, spans[index])} (cites {', '.join(str(n) for n in sorted(claims[index]))})" for index in order
                            if any(claim_number[index] == claim for claim, _ in sent))
    listed = "\n".join(f"claim {claim}, source {source}" for claim, source in sent)
    user = f"<sources>\n{source_block}\n</sources>\n<claims>\n{claim_block}\n</claims>\n<pairs>\n{listed}\n</pairs>"
    meter.for_task(TASK, 1)
    model = config.model_for(TASK)
    answer = meter.complete_json(model=model, system=VERIFY_SYSTEM, user=user, schema_name="citation_check", schema=VERIFY_SCHEMA,
                                 max_tokens=min(MAX_REPLY_TOKENS, BASE_TOKENS + PER_PAIR_TOKENS * len(sent)), reasoning_effort="low", retries=0)
    verdicts: dict[tuple[int, int], str] = {}
    for entry in answer.get("results") or []:
        if isinstance(entry, dict) and isinstance(entry.get("claim"), int) and isinstance(entry.get("source"), int) and entry.get("verdict") in ("supported", "partial", "unsupported"):
            verdicts[(entry["claim"], entry["source"])] = entry["verdict"]

    removed: list[dict] = []
    partial_markers: list[list[int]] = []
    unchecked_markers: list[list[int]] = []
    pieces: list[str] = []
    cursor = 0
    surviving = 0
    for marker, numbers in occurrences:
        claim = claim_number[span_index(marker.start(2))]
        keep: list[int] = []
        flags: list[tuple[int, str]] = []
        for number in numbers:
            verdict = verdicts.get((claim, number))
            if verdict == "unsupported":
                removed.append({"source": number, "claim": _claim_text(text, spans[span_index(marker.start(2))])[:200]})
                continue
            keep.append(number)
            flags.append((number, verdict or "unchecked"))
        pieces.append(text[cursor:marker.start()])
        cursor = marker.end()
        if not keep:
            continue
        pieces.append(f"{marker.group(1)}[{', '.join(str(number) for number in keep)}]")
        for number, verdict in flags:
            if verdict == "partial":
                partial_markers.append([surviving, number])
            elif verdict == "unchecked":
                unchecked_markers.append([surviving, number])
        surviving += 1
    pieces.append(text[cursor:])
    new_text = "".join(pieces)
    new_cited: list[int] = []
    for marker in _MARKER.finditer(new_text):
        for number in _numbers(marker.group(2)):
            if number in rows and number not in new_cited:
                new_cited.append(number)
    record = {
        "checked": not skipped and not unchecked_markers, "model": model, "prompt_version": VERIFY_VERSION, "pairs": len(sent),
        "supported": sum(1 for verdict in verdicts.values() if verdict == "supported"), "partial": len(partial_markers), "unsupported": len(removed),
        "not_checked": len(unchecked_markers) + len(skipped), "partial_markers": partial_markers, "unchecked_markers": unchecked_markers, "removed": removed,
    }
    if not record["checked"]:
        record["reason"] = "incomplete"
    return Checked(new_text, new_cited, record)


def _source_entry(row: sqlite3.Row, chars: int) -> str:
    year = (row["published"] or "")[:4]
    label = ", ".join(part for part in (row["authors"], row["venue"], year) if part)
    excerpt = context._plain((row["excerpt"] or "").strip())[:chars]
    body = excerpt if excerpt else "(no text held: only the title, authors, venue and year above can be relied on)"
    return f"[{row['ordinal']}] {context._plain(row['title'])} ({context._plain(label)})\n<source_text>{body}</source_text>"
