"""A long classification run must not hold the database's write lock: the web app writes while the worker runs."""

import sqlite3

from pia.intel.classify import COMMIT_EVERY, TopicMatcher, classify_new
from platform_helpers import add_item, add_source, lexicon, make_db, topic_id


def test_the_needle_precheck_does_not_change_what_matches():
    conn = make_db()
    rag, rust = topic_id(conn, "Retrieval-augmented generation"), topic_id(conn, "Rust")
    matcher = TopicMatcher.load(conn)
    assert matcher.match("A RAG pipeline", "") == {rag: 1.0}
    assert matcher.match("Storage costs", "") == {}  # 'rag' inside 'storage' is not a match
    assert matcher.match("Weekly news", "we rewrote it in rust last year") == {rust: 0.6}
    assert matcher.match("rag is not RAG", "") == {rag: 1.0}  # the short capitalised alias matches case-sensitively, as before
    assert matcher.match("rag only in lower case", "") == {}


def test_classification_commits_in_chunks_so_the_write_lock_is_released(tmp_path):
    path = tmp_path / "pia.db"
    conn = make_db(path)
    source = add_source(conn)
    total = COMMIT_EVERY * 2 + 5
    for n in range(total):
        add_item(conn, f"Notes on item {n}", source=source, process=False)

    commits = []

    class Spy:  # a sqlite3.Connection cannot be patched, so wrap it
        def __init__(self, inner):
            self._inner = inner

        def commit(self):
            commits.append(self._inner.execute("SELECT COUNT(*) FROM items WHERE stage = 'classified'").fetchone()[0])
            return self._inner.commit()

        def __getattr__(self, name):
            return getattr(self._inner, name)

    assert classify_new(Spy(conn), lexicon()) == total
    # Commits happened part-way, with the finished work already stored (so an interrupted run keeps it) ...
    assert len(commits) >= 3 and commits[0] < total

    # ... and in between, another connection (the web app) could write without waiting.
    class Probe(Spy):
        def commit(self):
            self._inner.commit()
            other = sqlite3.connect(str(path), timeout=0.2)
            other.execute("UPDATE items SET title = 'edited elsewhere' WHERE id = 1")  # raises if the lock were still held
            other.commit()
            other.close()
            commits.append("probed")

    for n in range(total, total + COMMIT_EVERY + 5):
        add_item(conn, f"More notes {n}", source=source, process=False)
    commits.clear()
    classify_new(Probe(conn), lexicon())
    assert "probed" in commits
