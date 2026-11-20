"""The Discussions page's pure logic, run with Node: the server-sent-events parser, the stream client and wording helpers."""

import shutil
import subprocess

import pytest

from pia.server.app import STATIC_DIR

NODE = shutil.which("node")

SSE_TEST = r"""
import assert from "node:assert/strict";
import { createSseParser, eventData } from "./sse.js";
import { ApiError, streamPost } from "./api.js";
import { startedFrom } from "./util.js";

const collect = (chunks, finish = true) => {
  const out = [];
  const parser = createSseParser((event) => out.push(event));
  for (const chunk of chunks) parser.push(chunk);
  if (finish) parser.end();
  return out;
};

const stream = 'event: owner\ndata: {"id": 1}\n\nevent: delta\ndata: {"text": "Hel"}\n\n: keepalive\n\nevent: delta\ndata: {"text": "lo \\u00e9 \\ud83d\\ude00"}\n\nevent: done\ndata: {"message": {"id": 2}}\n\n';
const expected = [
  { event: "owner", data: '{"id": 1}' }, { event: "delta", data: '{"text": "Hel"}' },
  { event: "delta", data: '{"text": "lo \\u00e9 \\ud83d\\ude00"}' }, { event: "done", data: '{"message": {"id": 2}}' },
];
assert.deepEqual(collect([stream]), expected);

// however the network splits the bytes, the same events come out: split at every position, and one character at a time
for (let at = 0; at <= stream.length; at += 1) assert.deepEqual(collect([stream.slice(0, at), stream.slice(at)]), expected, "split at " + at);
assert.deepEqual(collect([...stream]), expected);

// Windows line endings, even split between \r and \n, and a lone \r
const crlf = stream.replace(/\n/g, "\r\n");
assert.deepEqual(collect([crlf]), expected);
for (let at = 0; at <= crlf.length; at += 1) assert.deepEqual(collect([crlf.slice(0, at), crlf.slice(at)]), expected, "crlf split at " + at);
assert.deepEqual(collect([stream.replace(/\n/g, "\r")]), expected);

// comments are ignored; a missing event name is "message"; several data lines join with a newline; one leading space is dropped
assert.deepEqual(collect([": hi\n\ndata: a\ndata:  b\n\n"]), [{ event: "message", data: "a\n b" }]);
assert.deepEqual(collect(["event: x\ndata:y\n\n"]), [{ event: "x", data: "y" }]);
assert.deepEqual(collect(["\n\n\n"]), []);

// a final event without its blank line is delivered at the end, not before
assert.deepEqual(collect(["event: done\ndata: {}"], false), []);
assert.deepEqual(collect(["event: done\ndata: {}"]), [{ event: "done", data: "{}" }]);

assert.deepEqual(eventData({ data: '{"a": 1}' }), { a: 1 });
assert.equal(eventData({ data: "not json" }), null);

// ---- streamPost, with a fake fetch ----
const encoder = new TextEncoder();
const bodyOf = (chunks, failAfter) => {
  let next = 0;
  return new ReadableStream({  // one chunk per read; when failAfter is set the read after the last chunk fails
    pull(controller) {
      if (next < chunks.length) controller.enqueue(encoder.encode(chunks[next++]));
      else if (failAfter) controller.error(new TypeError("network error"));
      else controller.close();
    },
  });
};
const respond = (status, body, json) => ({ ok: status < 200 || status >= 300 ? false : true, status, body, json: async () => { if (json === undefined) throw new Error("no body"); return json; } });

let seen = null;
globalThis.fetch = async (path, options) => { seen = { path, options }; return respond(200, bodyOf([stream.slice(0, 30), stream.slice(30)])); };
let received = [];
const result = await streamPost("/api/discussions/3/messages", { text: "hi", input_mode: "text" }, (name, data) => received.push([name, data]), undefined);
assert.deepEqual(result, { aborted: false });
assert.deepEqual(received.map(([name]) => name), ["owner", "delta", "delta", "done"]);
assert.deepEqual(received[2][1], { text: "lo é 😀" });
assert.equal(seen.path, "/api/discussions/3/messages");
assert.equal(seen.options.method, "POST");
assert.equal(seen.options.headers["Content-Type"], "application/json");
assert.deepEqual(JSON.parse(seen.options.body), { text: "hi", input_mode: "text" });

// an event that is not JSON is skipped; unknown events still reach the page (it ignores what it does not know)
globalThis.fetch = async () => respond(200, bodyOf(["event: delta\ndata: oops\n\nevent: future\ndata: {\"x\": 1}\n\n"]));
received = [];
await streamPost("/p", {}, (name, data) => received.push([name, data]));
assert.deepEqual(received, [["future", { x: 1 }]]);

// refused before the stream: the server's words reach the owner
globalThis.fetch = async () => respond(409, null, { detail: "A reply is still being written." });
await assert.rejects(streamPost("/p", {}, () => {}), (error) => error instanceof ApiError && error.status === 409 && error.message === "A reply is still being written.");
globalThis.fetch = async () => respond(422, null, { detail: [{ msg: "x" }] });
await assert.rejects(streamPost("/p", {}, () => {}), (error) => error.status === 422);
globalThis.fetch = async () => respond(503, null);
await assert.rejects(streamPost("/p", {}, () => {}), (error) => error.status === 503 && /503/.test(error.message));

// the server cannot be reached
globalThis.fetch = async () => { throw new TypeError("Failed to fetch"); };
await assert.rejects(streamPost("/p", {}, () => {}), (error) => error.status === 0 && /not reachable/.test(error.message));

// the connection drops mid-reply: the events already received were delivered, then it rejects
globalThis.fetch = async () => respond(200, bodyOf(['event: delta\ndata: {"text": "partial"}\n\n'], true));
received = [];
await assert.rejects(streamPost("/p", {}, (name, data) => received.push([name, data])), (error) => error.status === 0 && /lost/.test(error.message));
assert.deepEqual(received, [["delta", { text: "partial" }]]);

// Stop: aborting resolves quietly, before or during the stream
const controller = new AbortController();
globalThis.fetch = async (path, options) => {
  const body = new ReadableStream({ start(c) { c.enqueue(encoder.encode('event: delta\ndata: {"text": "one"}\n\n')); options.signal.addEventListener("abort", () => c.error(Object.assign(new Error("aborted"), { name: "AbortError" }))); } });
  return respond(200, body);
};
received = [];
const pending = streamPost("/p", {}, (name, data) => { received.push(name); if (name === "delta") controller.abort(); }, controller.signal);
assert.deepEqual(await pending, { aborted: true });
assert.deepEqual(received, ["delta"]);
globalThis.fetch = async () => { throw Object.assign(new Error("aborted"), { name: "AbortError" }); };
assert.deepEqual(await streamPost("/p", {}, () => {}, controller.signal), { aborted: true });

assert.equal(startedFrom("paper"), "Started from a paper");
assert.equal(startedFrom("article"), "Started from an article");
assert.equal(startedFrom("mystery"), "Started from an item");
console.log("ok");
"""


@pytest.mark.skipif(NODE is None, reason="Node.js is not installed")
def test_the_sse_parser_stream_client_and_wording_run_correctly(tmp_path):
    for name in ("sse.js", "api.js", "util.js"):
        shutil.copy(STATIC_DIR / "js" / name, tmp_path / name)
    (tmp_path / "check.mjs").write_text(SSE_TEST, encoding="utf-8")
    (tmp_path / "package.json").write_text('{"type": "module"}', encoding="utf-8")
    result = subprocess.run([NODE, "check.mjs"], cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0 and result.stdout.strip() == "ok", result.stdout + result.stderr


