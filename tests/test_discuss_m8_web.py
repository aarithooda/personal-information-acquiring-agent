"""M8: the reader's dwell timer and the Learning tab's pure logic, run by Node with a fake clock (no browser, no network), plus checks that
the front end is wired as the owner's rules require: reading time is measured only here, and nothing on these paths marks an item read."""

from __future__ import annotations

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
import { MIN_SECONDS, createDwell } from "./js/dwell.js";
import { GROUP_KIND, inGroup, leadEvidence, minutesText, shortDate } from "./js/learning-logic.js";

const make = (minSeconds) => {
  const clock = { t: 0 };
  const sent = [];
  const timer = createDwell({ now: () => clock.t, send: (s) => sent.push(s), minSeconds });
  return { clock, sent, timer, wait: (seconds) => { clock.t += seconds * 1000; } };
};

assert.equal(MIN_SECONDS, 45);

// nothing counts until text is showing
{
  const { timer, wait, sent } = make();
  wait(100);
  assert.equal(timer.seconds(), 0);
  assert.equal(timer.flush(), false); assert.deepEqual(sent, []);
}
// 44 seconds with text showing sends nothing; 45 sends once
{
  const { timer, wait, sent } = make();
  timer.setReadable(true);
  wait(44.9);
  assert.equal(timer.flush(), false); assert.deepEqual(sent, []);
  wait(0.2);
  assert.equal(timer.flush(), true); assert.deepEqual(sent, [45]);
  wait(500);
  assert.equal(timer.flush(), false, "reported once per opening"); assert.deepEqual(sent, [45]);
}
// time while the tab is hidden is not counted
{
  const { timer, wait, sent } = make();
  timer.setReadable(true);
  wait(30);
  timer.setVisible(false);
  wait(600);                       // away for ten minutes
  assert.equal(timer.flush(), false, "30 s of reading is not enough, whatever the clock says");
  timer.setVisible(true);
  wait(14);                        // 44 s in all
  assert.equal(timer.flush(), false);
  wait(2);                         // 46 s
  assert.equal(timer.flush(), true); assert.deepEqual(sent, [46]);
}
// time with no text showing is not counted either; the clock resumes when text appears
{
  const { timer, wait, sent } = make();
  timer.setReadable(true); wait(20);
  timer.setReadable(false); wait(300);
  timer.setReadable(true); wait(20);
  assert.equal(Math.round(timer.seconds()), 40);
  assert.equal(timer.flush(), false); assert.deepEqual(sent, []);
}
// flushing under the minimum keeps counting (a hide-then-return does not lose the time already read)
{
  const { timer, wait, sent } = make();
  timer.setReadable(true); wait(30);
  assert.equal(timer.flush(), false);
  wait(20);
  assert.equal(timer.flush(), true); assert.deepEqual(sent, [50]);
}
// stop (the reader closed after reporting, or the item changed): nothing more is counted or sent
{
  const { timer, wait, sent } = make();
  timer.setReadable(true); wait(10);
  timer.stop(); wait(600);
  assert.equal(timer.flush(), false); assert.deepEqual(sent, []);
  assert.equal(Math.round(timer.seconds()), 10);
}
// closing the reader at exactly the threshold reports it
{
  const { timer, wait, sent } = make();
  timer.setReadable(true); wait(45);
  timer.flush(); timer.stop();
  assert.deepEqual(sent, [45]);
}

// ---- Learning tab logic
const concept = (level, kinds, events = []) => ({ level, kinds, events });
assert.equal(inGroup(concept("understood", ["understood"]), "understood"), true);
assert.equal(inGroup(concept("asked", ["asked", "misconception"]), "understood"), false);
assert.equal(inGroup(concept("asked", ["asked", "misconception"]), "asked"), true);
assert.equal(inGroup(concept("asked", ["asked", "misconception"]), "corrected"), true);
assert.equal(inGroup(concept("not_understood", ["understood"]), "understood"), false, "the owner's correction decides the level group");
assert.equal(inGroup(concept("read", ["read", "encountered"]), "met"), true);
assert.equal(inGroup(concept("discussed", ["discussed"]), "met"), false);
assert.equal(inGroup(concept("understood", ["connected"]), "connections"), true);
const events = [{ kind: "discussed", id: 1, discussion_id: 4 }, { kind: "understood", id: 2, discussion_id: 4, message_id: 9 }];
assert.equal(leadEvidence(concept("understood", ["understood"], events), "understood").message_id, 9);
assert.equal(leadEvidence(concept("read", ["read"], [{ kind: "read", id: 3, item_id: 8 }]), "met").item_id, 8);
assert.equal(leadEvidence(concept("read", [], []), "met"), null);
assert.equal(minutesText(30), "Read for about a minute");
assert.equal(minutesText(185), "Read for 3 min");
assert.equal(shortDate("not a date"), "");
assert.match(shortDate("2026-11-12T10:00:00+00:00"), /^12 Nov/);
assert.deepEqual(Object.keys(GROUP_KIND), ["understood", "discussed", "asked", "corrected", "connections"]);
console.log("ok");
"""


@pytest.mark.skipif(NODE is None, reason="Node.js is not installed")
def test_dwell_timer_and_learning_logic_in_node(tmp_path):
    (tmp_path / "js").mkdir()
    for name in ("dwell.js", "learning-logic.js"):
        shutil.copy(JS / name, tmp_path / "js" / name)
    (tmp_path / "check.mjs").write_text(CHECK, encoding="utf-8")
    (tmp_path / "package.json").write_text('{"type": "module"}', encoding="utf-8")
    result = subprocess.run([NODE, "check.mjs"], cwd=tmp_path, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0 and result.stdout.strip() == "ok", result.stdout + result.stderr


def code_of(name: str) -> str:
    return re.sub(r"//[^\n]*", "", (JS / name).read_text(encoding="utf-8"))


def test_the_reader_reports_dwell_and_the_learning_files_never_touch_the_read_state():
    item = code_of("item.js")
    assert 'from "./dwell.js"' in item and "api.dwell(id, seconds)" in item and 'visibilityState !== "hidden"' in item and '"visibilitychange"' in item
    for name in ("dwell.js", "learning.js", "learning-logic.js"):
        code = code_of(name)
        assert not re.search(r"api\.(open|setState|markRead)\b|read_at|opened_at", code), name
    api = (JS / "api.js").read_text(encoding="utf-8")
    assert "/dwell" in api and "keepalive: true" in api


def test_the_learning_tab_is_in_interests_with_the_one_line_on_learned_and_pause_in_settings():
    manage = (JS / "manage.js").read_text(encoding="utf-8")
    assert '["learning", "Learning"]' in manage and "<${LearningTab}" in manage
    assert "Learned is what you seem to want to see more of" in manage and "is what you have explored and understood" in manage
    assert "<${PauseLearning}" in manage and "api.setLearningPaused" in manage
    learning = (JS / "learning.js").read_text(encoding="utf-8")
    for needle in ("I understand this", "I don't understand this yet", "Let PIA decide", "Articles read", "Articles discussed", "Pause learning", "undo:", 'buildRoute(["discuss"'):
        assert needle in learning, needle
    assert "{ m: event.message_id }" in learning


def test_the_discussion_page_scrolls_to_and_highlights_the_linked_message():
    discuss = (JS / "discuss.js").read_text(encoding="utf-8")
    assert "route.query.m" in discuss and "scrollIntoView" in discuss and "target=${flash === message.id}" in discuss
    css = (STATIC_DIR / "app.css").read_text(encoding="utf-8")
    assert ".msg.target" in css
