"""M9: the learning record's front end. The Markdown the Copy button produces, and the margin action's rules, are tested in Node (no DOM, no network);
the rest checks that the page is wired as the spec says: the record is only requested by a click, rendered through the safe renderer, and deleting it
is a plain record delete (not the discussion's confirmation dialog, not a call that touches the conversation)."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which("node")
STATIC_DIR = Path(__file__).resolve().parents[1] / "src" / "pia" / "server" / "static"
JS = STATIC_DIR / "js"

CHECK = r"""
import assert from "node:assert/strict";
import { SECTIONS, canMakeRecord, recordActionLabel, recordMarkdown, sourceMarkdown, staleNote } from "./js/record-logic.js";

const sources = [
  { ordinal: 1, title: "A survey [of] the paradox", url: "https://arxiv.org/abs/2301.00001" },
  { ordinal: 2, title: "A library note", url: "" },
  { ordinal: 3, title: "Odd link", url: "javascript:alert(1)" },
];
const record = {
  title: "Why small black holes evaporate faster",
  key_concepts: [{ name: "Hawking radiation", explanation: "Thermal emission.\nIts temperature scales as 1/M." }],
  explanations: [{ question: "Why do small holes evaporate faster?", answer: "Their temperature is higher." }, { question: "Second?", answer: "# not a heading" }],
  conclusions: ["Evaporation speeds up as mass falls."],
  open_questions: [],
  related_topics: ["Thermodynamics", "Quantum fields"],
  next_steps: [{ text: "Read the survey.", source: 1 }, { text: "Read the note.", source: 2 }, { text: "No source.", source: null }, { text: "Gone source.", source: 9 }, { text: "Odd.", source: 3 }],
};

assert.deepEqual(SECTIONS.map(([key]) => key), ["key_concepts", "explanations", "conclusions", "open_questions", "related_topics", "next_steps"]);

const md = recordMarkdown(record, sources, { dateLabel: "20 November 2026", anchorTitle: "Black holes are not quite black" });
assert.equal(md, [
  "# Why small black holes evaporate faster",
  "",
  '*Learning record, 20 November 2026, started from "Black holes are not quite black"*',
  "",
  "## Key concepts",
  "",
  "- **Hawking radiation**: Thermal emission. Its temperature scales as 1/M.",
  "",
  "## Important explanations",
  "",
  "**Why do small holes evaporate faster?**",
  "Their temperature is higher.",
  "",
  "**Second?**",
  "\\# not a heading",
  "",
  "## Conclusions",
  "",
  "- Evaporation speeds up as mass falls.",
  "",
  "## Related topics",
  "",
  "- Thermodynamics",
  "- Quantum fields",
  "",
  "## Next steps",
  "",
  "- Read the survey. ([A survey of the paradox](https://arxiv.org/abs/2301.00001))",
  "- Read the note. (A library note)",
  "- No source.",
  "- Gone source.",
  "- Odd. (Odd link)",
  "",
].join("\n"), "empty sections (open questions) are left out, a source is written out, a line never restructures the notes");
assert.ok(md.endsWith("\n") && !md.endsWith("\n\n"));
assert.equal(sourceMarkdown(1, sources), "[A survey of the paradox](https://arxiv.org/abs/2301.00001)");
assert.equal(sourceMarkdown(3, sources), "Odd link", "only http(s) addresses become links");
assert.equal(sourceMarkdown(9, sources), "");

// bare minimum: no title, no date
assert.equal(recordMarkdown({ title: "", key_concepts: [], explanations: [], conclusions: ["One."], open_questions: [], related_topics: [], next_steps: [] }, []), "# Learning record\n\n## Conclusions\n\n- One.\n");

assert.equal(staleNote({ stale: false }), "");
assert.match(staleNote({ stale: true }), /Regenerate/);
assert.equal(recordActionLabel({ writing: false, has: false }), "Make a learning record");
assert.equal(recordActionLabel({ writing: true, has: false }), "Writing the record…");
assert.equal(recordActionLabel({ writing: false, has: true }), "Go to the learning record");

const said = [{ id: 1, role: "owner", content: "q", status: "complete" }, { id: 2, role: "assistant", content: "a", status: "complete" }];
assert.equal(canMakeRecord(said, false), true);
assert.equal(canMakeRecord(said, true), false, "never while a reply is being written");
assert.equal(canMakeRecord([said[0]], false), false, "needs PIA's answer as well");
assert.equal(canMakeRecord([said[0], { id: 3, role: "assistant", content: "x", status: "failed" }], false), false);
assert.equal(canMakeRecord([said[0], { id: "local-1", role: "assistant", content: "x", status: "interrupted" }], false), false);
assert.equal(canMakeRecord([], false), false);
console.log("ok");
"""


@pytest.mark.skipif(NODE is None, reason="Node.js is not installed")
def test_copy_as_markdown_and_the_margin_rules_in_node(tmp_path):
    (tmp_path / "js").mkdir()
    shutil.copy(JS / "record-logic.js", tmp_path / "js" / "record-logic.js")
    (tmp_path / "check.mjs").write_text(CHECK, encoding="utf-8")
    (tmp_path / "package.json").write_text('{"type": "module"}', encoding="utf-8")
    result = subprocess.run([NODE, "check.mjs"], cwd=tmp_path, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0 and result.stdout.strip() == "ok", result.stdout + result.stderr


def code_of(name: str) -> str:
    return re.sub(r"//[^\n]*", "", (JS / name).read_text(encoding="utf-8"))


def test_the_record_is_requested_only_by_a_click_and_rendered_safely():
    ui, page, api = code_of("record-ui.js"), code_of("discuss.js"), (JS / "api.js").read_text(encoding="utf-8")
    assert "api.makeRecord(" in page and page.count("api.makeRecord(") == 1
    # only the click handlers (makeRecord, passed to a button's onClick or the section's onMake) start it: never an effect, timer or load
    assert re.search(r"const makeRecord = \(\) => \{", page)
    assert not re.search(r"useEffect\([^)]*makeRecord", page) and "setTimeout(makeRecord" not in page and "setInterval(makeRecord" not in page
    assert "api.makeRecord" not in ui and "api.makeRecord" not in code_of("discussions-library.js")
    assert '"POST", `/api/discussions/${id}/record`' in api and '"DELETE", `/api/discussions/${id}/record`' in api
    assert "dangerouslySetInnerHTML" not in ui and "<${Markup}" in ui and "onCite=${onCite}" in ui
    assert "Regenerate" in ui and "record.stale &&" in ui and "Copy as Markdown" in ui and "InlineConfirm" in ui
    assert "api.deleteDiscussion" not in page.split("removeRecord")[1].split("recordReady")[0]
    for text in ("Make a learning record", "Writing the record"):
        assert text in (JS / "record-logic.js").read_text(encoding="utf-8")


def test_the_record_follows_the_conversation_and_sits_after_the_ink_rule():
    css = (STATIC_DIR / "app.css").read_text(encoding="utf-8")
    assert re.search(r"\.record \{[^}]*border-top: 2px solid var\(--ink\)", css)
    page = (JS / "discuss.js").read_text(encoding="utf-8")
    assert "setRecord(fresh.record || null)" in page   # a refresh after a new reply brings the stale flag
