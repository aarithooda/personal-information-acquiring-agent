"""Discussions milestone 2, front end: the shared deletion dialog and its flow (run with Node), and what the pages may do."""

import shutil
import subprocess

import pytest

from pia.server.app import STATIC_DIR

NODE = shutil.which("node")


def read_js(name):
    return (STATIC_DIR / "js" / name).read_text(encoding="utf-8")


def test_discussion_pages_render_text_only_and_never_html():
    for name in ("discuss.js", "discussions-library.js", "delete-dialog.js", "delete-flow.js"):
        page = read_js(name)
        for banned in ("innerHTML", "dangerouslySetInnerHTML", "insertAdjacentHTML", "eval("):
            assert banned not in page, (name, banned)


def test_delete_is_reachable_only_through_the_one_confirmation_dialog():
    # exactly one call to the API's delete, inside the flow's confirm(); every screen goes through the shared dialog component
    flow = read_js("delete-flow.js")
    assert flow.count("api.deleteDiscussion(") == 1 and "api.deleteDiscussion(discussion.id, true)" in flow
    assert flow.index("confirm()") < flow.index("api.deleteDiscussion(") and "!state.impact" in flow
    for name in ("discuss.js", "discussions-library.js", "feeds.js", "item.js", "app.js", "ui.js"):
        assert "deleteDiscussion(" not in read_js(name), name
    dialog = read_js("delete-dialog.js")
    assert 'role="alertdialog"' in dialog and 'aria-modal="true"' in dialog and "cancel.current?.focus()" in dialog and "useOverlay(" in dialog
    assert dialog.count("flow.confirm()") == 1 and "PIA has not learned anything from it yet." in dialog
    for name in ("discuss.js", "discussions-library.js"):
        page = read_js(name)
        assert "useDeleteDiscussion(" in page and "del.ask({" in page and "del.dialog" in page
        assert 'value === "delete"' in page  # the menu item only opens the dialog


DELETE_FLOW_TEST = r"""
import assert from "node:assert/strict";
import { createDeleteFlow, impactSummary } from "./delete-flow.js";
import { api } from "./api.js";

const tick = () => new Promise((resolve) => setTimeout(resolve, 0));
const impact = (extra = {}) => ({ messages: 14, sources: 3, has_record: true, understood: 2, discussed: 4, asked: 3, explored: 6, misconceptions: 1, connections: 0,
                                  items_discussed: [{ id: 9, title: "Black-hole evaporation" }], ...extra });

function setup(answer = impact(), failDelete = false) {
  const calls = [];
  const events = { deleted: [], errors: [] };
  const fake = {
    deletionImpact: (id) => { calls.push(["impact", id]); return answer instanceof Error ? Promise.reject(answer) : Promise.resolve(answer); },
    deleteDiscussion: (id, confirmed) => { calls.push(["delete", id, confirmed]); return failDelete ? Promise.reject(new Error("nope")) : Promise.resolve(); },
  };
  const flow = createDeleteFlow(fake, { onDeleted: (d) => events.deleted.push(d.id), onError: (m) => events.errors.push(m) });
  return { calls, events, flow };
}

const row = { id: 5, title: "Hawking" };

// opening the dialog only reads the impact; Cancel changes nothing
{
  const { calls, flow, events } = setup();
  flow.ask(row);
  assert.deepEqual(calls, [["impact", 5]]);
  assert.equal(flow.state.open, true);
  await tick();
  assert.equal(flow.state.impact.messages, 14);
  flow.cancel();
  assert.equal(flow.state.open, false);
  assert.deepEqual(calls, [["impact", 5]]);
  assert.deepEqual(events.deleted, []);
  assert.equal(await flow.confirm(), false);  // confirming a closed dialog does nothing
  assert.deepEqual(calls, [["impact", 5]]);
}

// confirming before the counts have arrived does nothing: the owner has not seen what would go
{
  const { calls, flow } = setup();
  flow.ask(row);
  assert.equal(await flow.confirm(), false);
  assert.deepEqual(calls, [["impact", 5]]);
}

// confirming after the counts: exactly one DELETE, with confirm=true, once even if clicked twice
{
  const { calls, flow, events } = setup();
  flow.ask(row);
  await tick();
  const first = flow.confirm();
  const second = flow.confirm();
  assert.equal(await second, false);
  assert.equal(await first, true);
  assert.deepEqual(calls, [["impact", 5], ["delete", 5, true]]);
  assert.deepEqual(events.deleted, [5]);
  assert.equal(flow.state.open, false);
}

// a failed impact request closes the dialog with the reason and deletes nothing; a failed delete reports and closes
{
  const { calls, flow, events } = setup(new Error("no such discussion"));
  flow.ask(row);
  await tick();
  assert.equal(flow.state.open, false);
  assert.deepEqual(events.errors, ["no such discussion"]);
  assert.deepEqual(calls, [["impact", 5]]);
  const again = setup(impact(), true);
  again.flow.ask(row);
  await tick();
  assert.equal(await again.flow.confirm(), false);
  assert.deepEqual(again.events.errors, ["nope"]);
  assert.deepEqual(again.events.deleted, []);
}

// asking about another discussion while the first impact is still loading shows only the second one
{
  let release;
  const calls = [];
  const slow = { deletionImpact: (id) => (id === 1 ? new Promise((resolve) => { release = () => resolve(impact({ messages: 1 })); }) : Promise.resolve(impact({ messages: 2 }))),
                 deleteDiscussion: (id, c) => { calls.push([id, c]); return Promise.resolve(); } };
  const flow = createDeleteFlow(slow, {});
  flow.ask({ id: 1, title: "a" });
  flow.ask({ id: 2, title: "b" });
  await tick();
  release();
  await tick();
  assert.equal(flow.state.impact.messages, 2);
  await flow.confirm();
  assert.deepEqual(calls, [[2, true]]);
}

// what the dialog says: zero lines are omitted
{
  const full = impactSummary(impact());
  assert.equal(full.lead, "This deletes the conversation (14 messages), its 3 sources and its learning record.");
  assert.deepEqual(full.learned, ["2 concepts you showed understanding of", "6 concepts discussed or asked about, 1 corrected misunderstanding", "that you discussed “Black-hole evaporation”"]);
  assert.equal(full.button, "Delete discussion and its learning");
  assert.equal(full.nothing, false);
  const small = impactSummary(impact({ sources: 0, has_record: false, understood: 0, explored: 0, misconceptions: 0, items_discussed: [] }));
  assert.equal(small.lead, "This deletes the conversation (14 messages).");
  assert.deepEqual(small.learned, []);
  assert.equal(small.nothing, true);
  assert.equal(small.button, "Delete discussion");
  const one = impactSummary(impact({ messages: 1, sources: 1, explored: 1, understood: 1, misconceptions: 0, connections: 2, has_record: false, items_discussed: [] }));
  assert.equal(one.lead, "This deletes the conversation (1 message) and its 1 source.");
  assert.deepEqual(one.learned, ["1 concept you showed understanding of", "1 concept discussed or asked about", "2 connections between concepts"]);
  // an older server without `explored`
  assert.deepEqual(impactSummary({ messages: 2, sources: 0, has_record: false, understood: 0, discussed: 2, asked: 1, misconceptions: 0, connections: 0, items_discussed: [] }).learned,
                   ["3 concepts discussed or asked about"]);
}

// the API method only adds confirm=true when told the owner confirmed
{
  const urls = [];
  globalThis.fetch = async (url, options) => { urls.push([options.method, url]); return { ok: true, status: 204, headers: { get: () => "" }, json: async () => ({}), text: async () => "" }; };
  await api.deleteDiscussion(3, true);
  await api.deleteDiscussion(3);
  await api.deleteDiscussion(3, "true");
  assert.deepEqual(urls, [["DELETE", "/api/discussions/3?confirm=true"], ["DELETE", "/api/discussions/3"], ["DELETE", "/api/discussions/3"]]);
}
console.log("ok");
"""


@pytest.mark.skipif(NODE is None, reason="Node.js is not installed")
def test_delete_never_calls_the_api_before_the_owner_confirms_in_the_dialog(tmp_path):
    for name in ("delete-flow.js", "api.js", "util.js", "sse.js"):
        shutil.copy(STATIC_DIR / "js" / name, tmp_path / name)
    (tmp_path / "check.mjs").write_text(DELETE_FLOW_TEST, encoding="utf-8")
    (tmp_path / "package.json").write_text('{"type": "module"}', encoding="utf-8")
    result = subprocess.run([NODE, "check.mjs"], cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0 and result.stdout.strip() == "ok", result.stdout + result.stderr
