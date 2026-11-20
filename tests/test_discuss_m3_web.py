"""The sources and citations wording of the discussion page (static/js/sources.js), run with Node, and a check that the page
renders model and source text only as text nodes and opens outside links safely."""

import re
import shutil
import subprocess

import pytest

from pia.server.app import STATIC_DIR

NODE = shutil.which("node")

CHECK = r"""
import assert from "node:assert/strict";
import { adapterName, joinNames, mergeSources, searchLines, searchSummary, sourceByline, sourceKindLabel, sourceYear, splitCitations } from "./sources.js";

// labels and bylines
assert.equal(sourceKindLabel({ kind: "arxiv" }), "Paper · arXiv");
assert.equal(sourceKindLabel({ kind: "library" }), "Your library");
assert.equal(sourceKindLabel({ kind: "wikipedia" }), "Encyclopedia");
assert.equal(sourceKindLabel({ kind: "something-new" }), "Source");
assert.equal(sourceYear({ published: "1999-07-01" }), "1999");
assert.equal(sourceYear({ published: "" }), "");
assert.equal(sourceYear({ published: "n.d." }), "");
assert.equal(sourceByline({ authors: "Maulik Parikh, Frank A. Wilczek", venue: "Phys. Rev. Lett.", published: "2000" }), "Maulik Parikh, Frank A. Wilczek · Phys. Rev. Lett. · 2000");
assert.equal(sourceByline({ authors: "", venue: "AI Lab", published: "" }), "AI Lab");
assert.equal(joinNames(["a"]), "a");
assert.equal(joinNames(["a", "b"]), "a and b");
assert.equal(joinNames(["a", "b", "c"]), "a, b and c");
assert.equal(adapterName("openalex"), "OpenAlex");

// the search line
const searched = [
  { adapter: "library", query: "hawking radiation", count: 1 },
  { adapter: "arxiv", query: "hawking radiation", count: 2 },
  { adapter: "openalex", query: "hawking radiation", count: 0, error: "is busy right now, so PIA skipped it this time (it asked for 31 s)" },
];
assert.equal(searchSummary(searched), "Searched your library, arXiv and OpenAlex · 3 results");
assert.equal(searchSummary([{ adapter: "arxiv", query: "q", count: 1 }]), "Searched arXiv · 1 result");
assert.equal(searchSummary(null), "");
assert.equal(searchSummary([]), "");
const lines = searchLines(searched);
assert.equal(lines.length, 3);
assert.deepEqual(lines[1], { key: "arxiv|hawking radiation", adapter: "ArXiv", query: "“hawking radiation”", result: "2 results", failed: false });
assert.equal(lines[2].failed, true);
assert.equal(lines[2].result, "OpenAlex is busy right now, so PIA skipped it this time (it asked for 31 s)");
assert.deepEqual(searchLines(undefined), []);

// citations: only numbers the discussion has become markers; everything else stays text, and nothing is dropped
const known = new Set([1, 2, 3]);
assert.deepEqual(splitCitations("No markers here.", known), [{ text: "No markers here." }]);
assert.deepEqual(splitCitations("Established [1]. Debated [2, 3] still.", known), [{ text: "Established " }, { cite: [1] }, { text: ". Debated " }, { cite: [2, 3] }, { text: " still." }]);
assert.deepEqual(splitCitations("An invented [9] and a mixed [1, 9].", known), [{ text: "An invented [9] and a mixed [1, 9]." }]);
assert.deepEqual(splitCitations("[1]", known), [{ cite: [1] }]);
assert.deepEqual(splitCitations("Link [text](https://x.org) and [a] and [1a]", known), [{ text: "Link [text](https://x.org) and [a] and [1a]" }]);
assert.deepEqual(splitCitations("anything [1]", new Set()), [{ text: "anything [1]" }]);
const rebuilt = (text) => splitCitations(text, known).map((part) => (part.cite ? `[${part.cite.join(", ")}]` : part.text)).join("");
for (const text of ["a [1] b [2,3] c", "[1][2][3]", "x [4] y [1]", "<b>[1]</b> [", "[1, 2, 3, 4]"]) assert.equal(rebuilt(text).replace(/\[(\d+),(\d+)\]/g, "[$1, $2]"), text.replace(/\[(\d+),(\d+)\]/g, "[$1, $2]"));

// merging a `sources` event keeps one entry per id, in ordinal order, and keeps what the page already knew (opened)
const merged = mergeSources([{ id: 2, ordinal: 2, title: "B", opened: true }, { id: 1, ordinal: 1, title: "A" }], [{ id: 3, ordinal: 3, title: "C" }, { id: 2, ordinal: 2, title: "B" }]);
assert.deepEqual(merged.map((source) => source.ordinal), [1, 2, 3]);
assert.equal(merged[1].opened, true);  // what the page already knew is kept
assert.deepEqual(mergeSources([], undefined), []);
console.log("ok");
"""


@pytest.mark.skipif(NODE is None, reason="Node.js is not installed")
def test_sources_wording_the_search_line_and_citation_parsing_run_correctly(tmp_path):
    shutil.copy(STATIC_DIR / "js" / "sources.js", tmp_path / "sources.js")
    (tmp_path / "check.mjs").write_text(CHECK, encoding="utf-8")
    (tmp_path / "package.json").write_text('{"type": "module"}', encoding="utf-8")
    result = subprocess.run([NODE, "check.mjs"], cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0 and result.stdout.strip() == "ok", result.stdout + result.stderr


def test_the_discussion_page_never_renders_model_or_source_text_as_html_and_opens_outside_links_safely():
    page = (STATIC_DIR / "js" / "discuss.js").read_text(encoding="utf-8")
    sources = (STATIC_DIR / "js" / "sources.js").read_text(encoding="utf-8")
    assert not re.search(r"innerHTML|dangerouslySetInnerHTML|insertAdjacentHTML|outerHTML", page + sources)
    outside = [line for line in page.splitlines() if 'target="_blank"' in line]
    assert outside and all('rel="noopener noreferrer"' in line for line in outside)
