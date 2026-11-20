"""Citation markers: `[3]` in a reply must correspond to a source PIA actually holds for the discussion.

Anything else is removed before the reply is saved, so the owner never sees a citation PIA cannot back. With no
sources (milestone 1) every marker is removed. Code spans, mathematics and Markdown links are left alone.
"""

import re

# [3]  [3, 4]  [3,4,5] : digits only, so "[link text](url)" and "[n]" prose are never touched.
_MARKER = re.compile(r"[ \t]?\[(\d{1,3}(?:\s*,\s*\d{1,3})*)\](?!\()")
# Spans left alone: code, and mathematics that looks like mathematics ($x \in [0, 1]$ is an interval, not citations).
# A dollar amount is not mistaken for maths, so "costs $5 [9] and $6" still has its invalid marker removed.
_FULLWIDTH_MARKER = re.compile(r"[【［〔](\d{1,3}(?:\s*[,，]\s*\d{1,3})*)[】］〕]")  # 【1】 ［1］ 〔1〕: how some models write a citation; read as [1] so it is validated and checked like one
_PROTECTED = re.compile(r"(```.*?```|`[^`\n]*`|\$\$.*?\$\$|\$[^$\n]*[\\^_=<>+][^$\n]*\$)", re.S)


# ---------- identifiers the model typed from memory ----------
# A model that is asked for papers will sometimes write an arXiv number, a DOI or a link from memory, and be wrong (M3
# hand-check: "the 1975 paper is arXiv:hep-th/9504047"). A citation marker is checked against the sources PIA holds;
# these are checked the same way. An identifier or link that is not one of the discussion's sources, its anchor, or
# something the owner wrote is replaced, so a made-up one never reaches the owner looking real.

ARXIV_DOI_PREFIX = "10.48550/arxiv."
LINK_REMOVED = "[link not verified]"
ID_REMOVED = "[identifier not verified]"
_MD_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")
_DASH = "-‐‑‒–—―−"  # the hyphen, and the look-alikes a model writes (non-breaking hyphen, dashes, minus)
_OLD_ARXIV = rf"[A-Za-z]{{2,}}(?:[{_DASH}][A-Za-z]{{2,}})?(?:\.[A-Za-z]{{2}})?/\d{{7}}"  # hep-th/9503048, math.AG/0101001
_NEW_ARXIV = r"\d{4}\.\d{4,5}"
_IDENTIFIER = re.compile(
    rf"(?P<arxiv>\barxiv\s*:\s*(?P<aid>{_OLD_ARXIV}|{_NEW_ARXIV})(?:v\d+)?|(?<![\w/.\-])(?P<bid>{_OLD_ARXIV})(?:v\d+)?(?!\w))"
    r"|(?P<url>https?://[^\s<>\"'\]]+)"
    r"|(?P<doi>\b(?:doi\s*:\s*)?(?P<did>10\.\d{4,9}/[^\s,;\"'<>\]]+))", re.I)
_ARXIV_IN_URL = re.compile(rf"arxiv\.org/(?:abs|pdf)/({_OLD_ARXIV}|{_NEW_ARXIV})", re.I)
_DASH_TABLE = {ord(char): "-" for char in _DASH}


def _arxiv_key(text: str) -> str:
    return text.translate(_DASH_TABLE).lower()


def _norm_url(url: str) -> str:
    url = url.rstrip(".,;:!?)").lower().removeprefix("https://").removeprefix("http://").removeprefix("www.")
    return url.rstrip("/")


class KnownIdentifiers:
    """The URLs, DOIs and arXiv numbers the reply may mention: those of the discussion's sources, its anchor, and any text
    the owner wrote. Built from plain strings so it needs no database."""

    def __init__(self, urls: list[str] = (), texts: list[str] = ()):
        self.urls: set[str] = set()
        self.dois: set[str] = set()
        self.arxiv: set[str] = set()
        for url in urls:
            self.add(url)
        for text in texts:
            for match in _IDENTIFIER.finditer(text or ""):
                self.add(match.group(0))

    def add(self, text: str) -> None:
        text = (text or "").strip()
        if not text:
            return
        self.urls.add(_norm_url(text))
        for found in _ARXIV_IN_URL.finditer(text):
            self.arxiv.add(_arxiv_key(found.group(1)))
        for found in _IDENTIFIER.finditer(text):
            if found.group("aid") or found.group("bid"):
                self.arxiv.add(_arxiv_key(found.group("aid") or found.group("bid")))
            if found.group("did"):
                self.dois.add(found.group("did").rstrip(".,;:").lower())
        lowered = text.lower()
        if "doi.org/" in lowered:
            doi = lowered.split("doi.org/", 1)[1].rstrip(".,;:/")
            self.dois.add(doi)
            if doi.startswith(ARXIV_DOI_PREFIX):  # an arXiv paper's own DOI names its arXiv number
                self.arxiv.add(re.sub(r"v\d+$", "", doi[len(ARXIV_DOI_PREFIX):]))

    def has(self, match: re.Match) -> bool:
        if match.group("aid") or match.group("bid"):
            return _arxiv_key(match.group("aid") or match.group("bid")) in self.arxiv
        if match.group("url"):
            url = match.group("url")
            if _norm_url(url) in self.urls:
                return True
            return any(_arxiv_key(found.group(1)) in self.arxiv for found in _ARXIV_IN_URL.finditer(url)) and "arxiv.org" in url.lower()
        did = match.group("did").rstrip(".,;:").lower()
        return did in self.dois or (did.startswith(ARXIV_DOI_PREFIX) and did[len(ARXIV_DOI_PREFIX):] in self.arxiv)


def strip_unverified(text: str, known: KnownIdentifiers) -> tuple[str, int]:
    """Replace every link, DOI and arXiv number that is not in `known`. Returns (text, how many were replaced). Code spans and
    mathematics are left alone. A Markdown link keeps its words and loses only its address."""
    removed = 0

    def mark(kind: str) -> str:
        nonlocal removed
        removed += 1
        return LINK_REMOVED if kind == "url" else ID_REMOVED

    def link(match: re.Match) -> str:
        nonlocal removed
        probe = _IDENTIFIER.fullmatch(match.group(2))
        if probe and known.has(probe):
            return match.group(0)
        removed += 1
        return match.group(1)

    def plain(match: re.Match) -> str:
        if known.has(match):
            return match.group(0)
        trailing = ""
        if match.group("url"):  # keep the sentence's own punctuation
            raw = match.group("url")
            stripped = raw.rstrip(".,;:!?)")
            trailing = raw[len(stripped):]
        return mark("url" if match.group("url") else "id") + trailing

    parts = _PROTECTED.split(text)
    for index in range(0, len(parts), 2):
        part = _MD_LINK.sub(link, parts[index])
        parts[index] = _IDENTIFIER.sub(plain, part)
    return "".join(parts), removed


def validate(text: str, allowed: set[int] | frozenset[int] = frozenset()) -> tuple[str, list[int], int]:
    """Returns (cleaned text, ordinals cited in order of first appearance, count of markers removed).
    A marker listing several numbers keeps the allowed ones and drops the rest; one with none left disappears."""
    cited: list[int] = []
    removed = 0

    def fix(match: re.Match) -> str:
        nonlocal removed
        numbers = [int(part) for part in re.split(r"\s*,\s*", match.group(1))]
        keep = [number for number in numbers if number in allowed]
        removed += len(numbers) - len(keep)
        for number in keep:
            if number not in cited:
                cited.append(number)
        if not keep:
            return ""  # also takes the space before the marker, so "text [9]." becomes "text."
        lead = match.group(0)[: len(match.group(0)) - len(match.group(0).lstrip(" \t"))]
        return f"{lead}[{', '.join(str(number) for number in keep)}]"

    parts = _PROTECTED.split(text)
    for index in range(0, len(parts), 2):  # even parts are outside code and maths; odd parts are the protected spans
        parts[index] = _MARKER.sub(fix, _FULLWIDTH_MARKER.sub(lambda m: "[" + re.sub(r"\s*[,，]\s*", ", ", m.group(1)) + "]", parts[index]))
    return "".join(parts), cited, removed
