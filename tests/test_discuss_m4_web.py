"""M4 on the page, run with Node: web sources are labelled by their site, the search line says when the web could not be checked
today, and the citation check's partial and not-checked results map onto the right markers (numbered the way the server numbers
them, see pia/discuss/verify.py)."""

import shutil
import subprocess

import pytest

from pia.server.app import STATIC_DIR

NODE = shutil.which("node")

CHECK = r"""
import assert from "node:assert/strict";
import { citationState, markerOffsets, numberCitations, searchLines, searchSummary, sourceByline, sourceKindLabel, splitCitations, verificationNote } from "./sources.js";

// a web page is a "Web page" and its byline is the site it is on
assert.equal(sourceKindLabel({ kind: "web" }), "Web page");
assert.equal(sourceByline({ kind: "web", authors: "", venue: "example.org", published: "" }), "example.org");

// the search line: a normal web search, a capped one, a failed one
const ok = [{ adapter: "library", query: "q", count: 0 }, { adapter: "web", query: "q", count: 2 }];
assert.equal(searchSummary(ok), "Searched your library and the web · 2 results");
const capped = [{ adapter: "library", query: "q", count: 1 }, { adapter: "arxiv", query: "q", count: 2 },
  { adapter: "web", query: "q", count: 0, capped: true, error: "could not be checked today (PIA's limit of 10 web searches a day is used up)" }];
assert.equal(searchSummary(capped), "Searched your library and arXiv · 3 results · The web could not be checked today");
assert.equal(searchSummary([capped[2]]), "The web could not be checked today");
const lines = searchLines(capped);
assert.equal(lines[2].failed, true);
assert.equal(lines[2].result, "the web could not be checked today (PIA's limit of 10 web searches a day is used up)");
const failed = [{ adapter: "web", query: "q", count: 0, error: "looked, but found no pages" }];
assert.equal(searchSummary(failed), "Searched the web · 0 results");
assert.equal(searchLines(failed)[0].result, "the web looked, but found no pages");

// markers are numbered across paragraphs, from 0, counting only markers whose numbers are all known
const known = new Set([1, 2, 3]);
const paragraphs = ["First [1] and an invented [9].", "Second [2, 3] and again [1].", "Third [3]."];
assert.deepEqual(markerOffsets(paragraphs, known), [0, 1, 3]);
const second = numberCitations(paragraphs[1], known, 1).filter((part) => part.cite);
assert.deepEqual(second.map((part) => part.index), [1, 2]);
// the saved text of the server's own check test (test_discuss_m4.py): its partial marker is [1, 3], the second marker, which cites source 3
const saved = numberCitations("Hawking derived the effect [1]. A made-up claim about trucks. A weaker echo [3]. Both together [1].", new Set([1, 2, 3, 4]), 0).filter((part) => part.cite);
assert.deepEqual(saved.map((part) => [part.index, part.cite[0]]), [[0, 1], [1, 3], [2, 1]]);
assert.deepEqual(splitCitations("a [1] b", known), [{ text: "a " }, { cite: [1] }, { text: " b" }]);  // the old shape is unchanged

// which number of which marker the check flagged
const verification = { checked: true, partial: [[1, 3]], unchecked: [[2, 1]], removed: 0 };
assert.equal(citationState(verification, 1, 3), "partial");
assert.equal(citationState(verification, 1, 2), "");
assert.equal(citationState(verification, 2, 1), "unchecked");
assert.equal(citationState(null, 0, 1), "");
assert.equal(citationState(undefined, 0, 1), "");

// the line under a reply about its check
assert.equal(verificationNote({ cited: [1], verification: { checked: true, partial: [], unchecked: [], removed: 0 } }), "");
assert.equal(verificationNote({ cited: [1], verification: { checked: true, partial: [], unchecked: [], removed: 1 } }), "1 citation was removed because its source did not support the sentence");
assert.equal(verificationNote({ cited: [], verification: { checked: true, partial: [], unchecked: [], removed: 2 } }), "2 citations were removed because their sources did not support the sentences");
assert.equal(verificationNote({ cited: [1], verification: { checked: false, partial: [], unchecked: [], removed: 0 } }), "Citations were not checked against their sources");
assert.equal(verificationNote({ cited: [1], verification: null }), "");
assert.equal(verificationNote({ cited: [], verification: null }), "");
console.log("ok");
"""


@pytest.mark.skipif(NODE is None, reason="Node.js is not installed")
def test_web_labels_the_capped_search_line_and_the_citation_check_markers(tmp_path):
    shutil.copy(STATIC_DIR / "js" / "sources.js", tmp_path / "sources.js")
    (tmp_path / "check.mjs").write_text(CHECK, encoding="utf-8")
    (tmp_path / "package.json").write_text('{"type": "module"}', encoding="utf-8")
    result = subprocess.run([NODE, "check.mjs"], cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0 and result.stdout.strip() == "ok", result.stdout + result.stderr
