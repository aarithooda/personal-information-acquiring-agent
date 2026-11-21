"""The Curiosity web app: its pure presentation rules (run with Node) and static rules on its files (docs/curiosity/PLAN.md, 10, 14.1, 15 M8)."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from pia.server.app import STATIC_DIR

NODE = shutil.which("node")
JS = STATIC_DIR / "js"

LOGIC = r"""
import assert from "node:assert/strict";
import * as c from "./curiosity-util.js";

// ---- card text ----
const card = { field: "strategy", angle: "puzzle", level: 3, minutes: 6 };
assert.equal(c.cardEyebrow(card, "Game theory"), "Game theory  ·  Puzzle  ·  Level 3  ·  6 min");
assert.equal(c.cardEyebrow({ ...card, angle: "nope", minutes: 0 }, ""), "strategy  ·  Level 3  ·  1 min");
assert.equal(c.minutesText(5.4), "5 min");
assert.equal(c.setSummary({ mix: { familiar: 3, adjacent: 3, unexpected: 2 }, cards: new Array(8).fill({}) }), "8 discoveries  ·  3 close to home, 3 next door, 2 far afield");
assert.equal(c.setSummary({ mix: { familiar: 0, adjacent: 0, unexpected: 1 }, cards: [{}] }), "1 discovery  ·  1 far afield");
assert.equal(c.setSummary(null), "");
assert.deepEqual(c.DIMENSION_NAMES, { familiar: "Familiar ground", adjacent: "Next door", unexpected: "Far afield" });

// ---- the margin note: titles in curly quotes become emphasis, and nothing is ever HTML ----
assert.deepEqual(c.marginNoteParts("Because you enjoyed “The Antikythera mechanism”"), [{ text: "Because you enjoyed ", em: false }, { text: "The Antikythera mechanism", em: true }]);
assert.deepEqual(c.marginNoteParts("Far afield: something new"), [{ text: "Far afield: something new", em: false }]);
assert.deepEqual(c.marginNoteParts("Connects to “A” and “B”."), [{ text: "Connects to ", em: false }, { text: "A", em: true }, { text: " and ", em: false }, { text: "B", em: true }, { text: ".", em: false }]);
assert.deepEqual(c.marginNoteParts("<img src=x onerror=alert(1)>"), [{ text: "<img src=x onerror=alert(1)>", em: false }]);
assert.deepEqual(c.marginNoteParts(""), []);

// ---- epistemic labels: unmarked means established; everything else says so and names its sources ----
assert.equal(c.epistemicLabel({ status: "established", refs: ["S1"] }), null);
assert.equal(c.epistemicLabel({ status: "bogus" }), null);
assert.deepEqual(c.epistemicLabel({ status: "hypothesis", refs: ["S1", "S3"] }), { label: "Hypothesis", hint: c.STATUS_HINTS.hypothesis, refs: "S1, S3" });
assert.equal(c.epistemicLabel({ status: "speculation", refs: [] }).label, "Speculation");
assert.equal(c.epistemicLabel({ status: "interpretation" }).refs, "");

// ---- sources: only http(s) is ever a link ----
assert.equal(c.sourceHref({ url: "https://example.org/a" }), "https://example.org/a");
for (const bad of ["javascript:alert(1)", "data:text/html,x", "//evil.example", "", null, undefined]) assert.equal(c.sourceHref({ url: bad }), null);
assert.equal(c.sourceTypeLabel({ kind: "paper", role: "deeper" }), "Paper");
assert.equal(c.sourceTypeLabel({ kind: "pia_item", role: "library" }), "From your library");
assert.equal(c.sourceTypeLabel({ kind: "mystery", role: "deeper" }), "Source");
assert.equal(c.sourceLine({ publisher: "Springer", year: "1968", doi: "10.1007/x", isbn: "9780521195331" }), "Springer  ·  1968  ·  doi:10.1007/x  ·  ISBN 9780521195331");
assert.equal(c.sourceLine({}), "");
assert.equal(c.verificationNote({ checked: 12, dropped: 1 }), "12 statements checked against the sources; 1 removed.");
assert.equal(c.verificationNote({ checked: 1, dropped: 0 }), "1 statement checked against the sources.");
assert.equal(c.verificationNote({ checked: 0 }), "");

// ---- the end of a set ----
assert.deepEqual(c.endOfSet({ setsLeft: 2, partial: false, preparing: false }), { lines: ["That was this set."], action: { kind: "new", label: "New set", note: "2 sets left today" } });
assert.equal(c.endOfSet({ setsLeft: 1, partial: false }).action.note, "1 set left today");
assert.deepEqual(c.endOfSet({ setsLeft: 0, partial: false }).action, { kind: "done", label: "", note: "That's today's sets. Come back tomorrow." });
assert.match(c.endOfSet({ setsLeft: 1, partial: true, preparing: true, pool: { screened: 3, candidates: 2 } }).lines[1], /preparing more discoveries \(5 in progress\)/);
assert.match(c.endOfSet({ setsLeft: 1, partial: true, preparing: false }).lines[1], /shorter than eight/);

// ---- one-tap ratings toggle off ----
assert.equal(c.toggleChoice(null, "very"), "very");
assert.equal(c.toggleChoice("very", "very"), null);
assert.equal(c.toggleChoice("very", "not"), "not");
assert.deepEqual(c.INTEREST_OPTIONS.map((o) => o[0]), ["very", "interesting", "neutral", "not", "knew"]);
assert.deepEqual(c.DIFFICULTY_OPTIONS.map((o) => o[0]), ["easy", "right", "hard"]);

// ---- dwell: active time only ----
{
  const t = new c.DwellTracker({ idle: 30 });
  t.start(0);
  for (let s = 1; s <= 10; s++) t.tick(s * 1000, true, true);                 // ten active seconds
  assert.equal(t.seconds, 10);
  for (let s = 11; s <= 20; s++) t.tick(s * 1000, false, true);               // tab hidden: nothing counts
  for (let s = 21; s <= 30; s++) t.tick(s * 1000, true, false);               // window unfocused: nothing counts
  assert.equal(t.seconds, 10);
  t.activity(30000);
  for (let s = 31; s <= 40; s++) t.tick(s * 1000, true, true);
  assert.equal(t.seconds, 20);
  for (let s = 41; s <= 120; s++) t.tick(s * 1000, true, true);               // no input since t=30: counts until t=60, then idle, so counting stops
  assert.equal(t.seconds, 40);
}
{
  const t = new c.DwellTracker();
  t.start(0);
  t.activity(60000);
  t.tick(60000, true, true);                                                  // a stalled timer (a sleeping laptop wakes) credits at most two seconds
  assert.equal(t.seconds, 2);
  assert.equal(new c.DwellTracker().take(5), null);                           // nothing to report
}
{
  const t = new c.DwellTracker();
  t.start(0);
  for (let s = 1; s <= 61; s++) { t.activity(s * 1000); t.tick(s * 1000, true, true); }
  t.reached(0); t.reached(3); t.reached(1);
  assert.deepEqual(t.take(5), { kind: "dwell", value: 61, ref: "sections=4/5" });
  assert.equal(t.take(5), null);                                              // seconds are consumed, so a second flush sends nothing
  t.reached(9);
  t.tick(62000, true, true);
  t.activity(62000);
  t.tick(63000, true, true);
  assert.equal(t.take(5).ref, "sections=5/5");                                // never more sections than exist
}

// ---- maths: a throw, or an unusable render, falls back to the source and never loses the formula ----
assert.deepEqual(c.mathOutcome(() => {}, "x^2"), { ok: true, source: "x^2" });
const failed = c.mathOutcome(() => { throw new Error("Unsupported function name: \\href"); }, "\\href{x}{y}");
assert.equal(failed.ok, false); assert.equal(failed.source, "\\href{x}{y}"); assert.match(failed.reason, /Unsupported function/);
assert.equal(c.mathOutcome(() => { throw "boom"; }, "q").reason, "boom");

// ---- the Interests tab ----
assert.deepEqual(c.fieldBar({ mean: 0.7, uncertainty: 0.1 }), { mean: 70, low: 60, high: 80 });
assert.deepEqual(c.fieldBar({ mean: 0.05, uncertainty: 0.4 }), { mean: 5, low: 0, high: 45 });
assert.equal(c.fieldCaption({ state: "established", level: 4, evidence: 3.25 }), "Established  ·  level 4  ·  3.3 of evidence");
assert.equal(c.fieldCaption({ state: "exploring", level: 3, evidence: 0 }), "Exploring  ·  level 3  ·  no evidence yet");
const order = c.sortFields([{ slug: "a", name: "A", state: "exploring", mean: 0.5 }, { slug: "b", name: "B", state: "emerging", mean: 0.6 }, { slug: "c", name: "C", state: "muted", mean: 0.9 }, { slug: "d", name: "D", state: "established", mean: 0.7 }]);
assert.deepEqual(order.map((f) => f.slug), ["b", "d", "a", "c"]);
console.log("ok");
"""


@pytest.mark.skipif(NODE is None, reason="Node.js is not installed")
def test_curiosity_presentation_rules(tmp_path):
    for name in ("util.js", "curiosity-util.js"):
        shutil.copy(JS / name, tmp_path / name)
    (tmp_path / "check.mjs").write_text(LOGIC, encoding="utf-8")
    (tmp_path / "package.json").write_text('{"type": "module"}', encoding="utf-8")
    result = subprocess.run([NODE, "check.mjs"], cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0 and result.stdout.strip() == "ok", result.stderr


@pytest.mark.skipif(NODE is None, reason="Node.js is not installed")
def test_the_curiosity_scripts_are_valid_javascript():
    for name in ("curiosity.js", "curiosity-util.js", "maths.js"):
        result = subprocess.run([NODE, "--check", str(JS / name)], capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, f"{name}: {result.stderr}"


def test_the_curiosity_scripts_render_text_only_and_name_no_outside_address():
    for name in ("curiosity.js", "curiosity-util.js", "maths.js"):
        text = (JS / name).read_text(encoding="utf-8")
        for banned in ("innerHTML", "outerHTML", "dangerouslySetInnerHTML", "document.write", "eval(", "insertAdjacentHTML", "new Function"):
            assert banned not in text, f"{name} uses {banned}"
        assert not re.search(r"https?://", text), f"{name} names an outside address"
    assert "textContent" in (JS / "maths.js").read_text(encoding="utf-8")  # the formula source is set as text, never parsed as markup


def test_links_in_the_curiosity_page_pass_the_http_check_and_open_safely():
    text = (JS / "curiosity.js").read_text(encoding="utf-8")
    for link in re.findall(r'<a [^>]*target="_blank"[^>]*>', text):
        assert 'rel="noopener noreferrer"' in link, link
    assert "sourceHref(source)" in text and "safeUrl(" in text


def test_temml_is_vendored_locally_with_its_licence_and_is_loaded_only_for_maths():
    folder = STATIC_DIR / "vendor" / "temml"
    assert (folder / "temml.min.js").stat().st_size > 100_000 and (folder / "Temml-Local.css").is_file() and (folder / "Temml.woff2").is_file()
    assert "MIT License" in (folder / "LICENSE-Temml.txt").read_text(encoding="utf-8")
    assert "Temml" in (STATIC_DIR / "THIRD_PARTY.md").read_text(encoding="utf-8")
    index = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert "temml" not in index.lower()  # not on every page
    css = (folder / "Temml-Local.css").read_text(encoding="utf-8")
    assert not re.search(r"@import|url\(['\"]?https?:", css)
    maths = (JS / "maths.js").read_text(encoding="utf-8")
    assert '"trust: false"' not in maths and "trust: false" in maths and "maxExpand" in maths and "securitypolicyviolation" in maths and 'setAttribute("alttext"' in maths


def test_curiosity_styles_use_tokens_not_literal_colours():
    css = (STATIC_DIR / "app.css").read_text(encoding="utf-8")
    block = css.split("/* ---------- Curiosity ---------- */", 1)[1]
    assert block.count("{") > 40
    assert not re.search(r"#[0-9a-fA-F]{3,8}\b|rgba?\(|hsl\(", block), "Curiosity styles must use the design tokens"


def test_the_shell_links_curiosity_in_the_rail_and_replaces_spaces_in_the_phone_tabs():
    app = (JS / "app.js").read_text(encoding="utf-8")
    assert 'href="#/curiosity" icon="compass" label="Curiosity"' in app
    tabbar = app.split("function TabBar", 1)[1].split("function SignIn", 1)[0]
    assert '"#/curiosity"' in tabbar and '"#/spaces"' not in tabbar and "spaces" in tabbar.split('"More"')[1]  # Spaces moved under More
    assert 'section === "curiosity" && arg === "d"' in app and "CuriositySets" in app
    manage = (JS / "manage.js").read_text(encoding="utf-8")
    assert 'phone-only" href="#/spaces"' in manage


def test_discovery_pages_record_reading_time_only_through_the_tracker():
    text = (JS / "curiosity.js").read_text(encoding="utf-8")
    assert "new DwellTracker()" in text and "visibilitychange" in text and "pagehide" in text and "curiosityEvent(d.id, payload, true)" in text
    api = (JS / "api.js").read_text(encoding="utf-8")
    assert "keepalive" in api and "/api/curiosity/discoveries/${id}/events" in api


def test_the_integrations_are_wired_into_library_palette_interests_and_system():
    feeds = (JS / "feeds.js").read_text(encoding="utf-8")
    assert '["discoveries", "Discoveries"]' in feeds and "LibraryDiscoveries" in feeds
    ui = (JS / "ui.js").read_text(encoding="utf-8")
    assert "curiositySearch" in ui and '"Discoveries"' in ui
    manage = (JS / "manage.js").read_text(encoding="utf-8")
    assert '["curiosity", "Curiosity"]' in manage and "CuriosityProfile" in manage and "data.curiosity" in manage and "curiosity_write" in manage
    text = (JS / "curiosity.js").read_text(encoding="utf-8")
    # a suggestion changes the main profile only through the existing calls, and only from a click
    accept = text.split("const accept = async", 1)[1].split("const reset", 1)[0]
    assert "api.weighDomain(entry.domain, 1.5)" in accept and "api.rateTopic(entry.topic_id, 2)" in accept
    assert "onClick=${() => onAccept(entry)}" in text
