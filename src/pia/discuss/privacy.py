"""Words that must never leave the machine inside a search query.

The owner's git-ignored files name their institution (`config/personal.toml`, section [university]) and, in
`config/interests.toml`, their name. A search query goes to third-party indexes, so a query that contains one of those
words is dropped rather than sent. The list is read from the owner's own files (never written in code, so the public
repository names nobody); with no such files the list is empty and nothing is dropped.
"""

import tomllib
from functools import lru_cache
from pathlib import Path

from pia.config import PROJECT_ROOT

MIN_TERM = 4  # shorter strings ("MIT", "UCL") are too likely to match ordinary words


@lru_cache(maxsize=1)
def private_terms(root: Path = PROJECT_ROOT) -> tuple[str, ...]:
    terms: list[str] = []
    for name, picks in (("personal.toml", (("university", "name"), ("university", "short"))), ("interests.toml", (("profile", "name"),))):
        path = root / "config" / name
        if not path.is_file():
            continue
        try:
            with open(path, "rb") as handle:
                data = tomllib.load(handle)
        except (OSError, tomllib.TOMLDecodeError):
            continue
        for section, key in picks:
            value = (data.get(section) or {}).get(key)
            if isinstance(value, str) and len(value.strip()) >= MIN_TERM and not value.strip().startswith("EXAMPLE"):
                terms.append(value.strip().lower())
    return tuple(terms)


def has_private_term(text: str, terms: tuple[str, ...] | None = None) -> bool:
    lowered = text.lower()
    return any(term in lowered for term in (private_terms() if terms is None else terms))
