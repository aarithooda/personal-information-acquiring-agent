"""M6: the voice input logic (static/js/voice.js), run by Node with fake microphone, recorder and clock. No browser, no network."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which("node")
STATIC_DIR = Path(__file__).resolve().parents[1] / "src" / "pia" / "server" / "static"

CHECK = r"""
import assert from "node:assert/strict";
import {
  HINTS, LIMIT_SECONDS, MIN_SECONDS, createVoice, formatClock, initialVoice, inputModeFor, micErrorMessage, needsReplaceConfirm, percentile,
  pickMimeType, retainsTranscript, summariseTimings, timings, usableTranscript, voiceReduce, voiceSupported,
} from "./js/voice.js";

const run = (state, ...events) => events.reduce(voiceReduce, state);

// ---- the pure state machine
{
  const idle = initialVoice();
  assert.deepEqual(idle, { phase: "idle", transcript: "", hint: "" });
  assert.equal(run(idle, { type: "start" }).phase, "recording");
  assert.equal(run(idle, { type: "stop", seconds: 5 }).phase, "idle", "stop without recording changes nothing");
  assert.equal(run(idle, { type: "transcript", text: "x", seconds: 4 }).phase, "idle", "a transcript nobody asked for is ignored");
  const heard = run(idle, { type: "start" }, { type: "stop", seconds: 6 });
  assert.equal(heard.phase, "transcribing");
  const review = voiceReduce(heard, { type: "transcript", text: " Why is the sky blue? ", seconds: 6 });
  assert.deepEqual(review, { phase: "review", transcript: "Why is the sky blue?", hint: "" });
  // too short: dropped, back to idle with a hint, never reaches transcribing
  const tap = run(idle, { type: "start" }, { type: "stop", seconds: 0.5 });
  assert.deepEqual(tap, { phase: "idle", transcript: "", hint: HINTS.tooShort });
  assert.equal(MIN_SECONDS, 1); assert.equal(LIMIT_SECONDS, 120);
  // an empty or sub-second transcript is discarded with a hint
  assert.deepEqual(run(heard, { type: "transcript", text: "  ", seconds: 6 }), { phase: "idle", transcript: "", hint: HINTS.empty });
  assert.equal(run(heard, { type: "transcript", text: "uh", seconds: 0.4 }).hint, HINTS.empty);
  assert.equal(usableTranscript("hello", 3), true); assert.equal(usableTranscript("hello", 0.5), false); assert.equal(usableTranscript("", 5), false);
  // cancelling returns to where the owner was: idle, or review when a transcript is still in the composer
  assert.deepEqual(run(idle, { type: "start" }, { type: "cancel" }), { phase: "idle", transcript: "", hint: HINTS.cancelled });
  assert.deepEqual(run(review, { type: "start" }, { type: "cancel" }), { phase: "review", transcript: "Why is the sky blue?", hint: HINTS.cancelled });
  assert.equal(run(review, { type: "start" }, { type: "stop", seconds: 3 }, { type: "failed", message: "Busy." }).phase, "review");
  assert.equal(run(review, { type: "start" }, { type: "stop", seconds: 3 }, { type: "failed", message: "Busy." }).hint, "Busy.");
  // a re-record whose transcript is empty keeps the old transcript in the composer
  const again = run(review, { type: "start" }, { type: "stop", seconds: 3 }, { type: "transcript", text: "", seconds: 3 });
  assert.deepEqual(again, { phase: "review", transcript: "Why is the sky blue?", hint: HINTS.empty });
  assert.equal(run(idle, { type: "error", message: HINTS.denied }).hint, HINTS.denied);
  // sent and cleared both return to idle with nothing pending
  assert.deepEqual(run(review, { type: "sent" }), initialVoice()); assert.deepEqual(run(review, { type: "clear" }), initialVoice());
  assert.equal(run(initialVoice(), { type: "restore", transcript: "again" }).phase, "review");
  assert.equal(run(review, { type: "bogus" }), review);
}

// ---- input_mode follows the composer
{
  const review = { phase: "review", transcript: "Why does the temperature go up as the hole shrinks", hint: "" };
  assert.equal(inputModeFor(review, review.transcript), "voice");
  assert.equal(inputModeFor(review, "Why does the temperature go up as the black hole shrinks"), "voice", "fixing a word keeps it spoken");
  assert.equal(inputModeFor(review, "why does the temperature go up"), "voice", "trimming keeps it spoken");
  assert.equal(inputModeFor(review, "What is entropy?"), "text", "typing over all of it makes it text");
  assert.equal(inputModeFor(review, ""), "text"); assert.equal(inputModeFor(review, "   "), "text");
  assert.equal(inputModeFor(initialVoice(), "typed from the start"), "text");
  assert.equal(inputModeFor({ phase: "recording", transcript: "x", hint: "" }, "x"), "text");
  // the same decision, made as the composer is edited
  assert.equal(run(review, { type: "edit", draft: "Why does the temperature go up as the black hole shrinks" }).phase, "review");
  assert.deepEqual(run(review, { type: "edit", draft: "" }), initialVoice());
  assert.deepEqual(run(review, { type: "edit", draft: "What is entropy?" }), initialVoice());
  assert.equal(run(initialVoice(), { type: "edit", draft: "typing" }).phase, "idle");
  assert.equal(retainsTranscript("hello", "hello"), true); assert.equal(retainsTranscript("Hello there", "hello"), true); assert.equal(retainsTranscript("bye", "hello"), false);
  assert.equal(retainsTranscript("a b c d e f g h", "one two three"), false);
  // re-recording asks first unless the composer is empty or an untouched transcript
  assert.equal(needsReplaceConfirm(initialVoice(), ""), false);
  assert.equal(needsReplaceConfirm(review, review.transcript), false);
  assert.equal(needsReplaceConfirm(review, review.transcript + " really"), true);
  assert.equal(needsReplaceConfirm(initialVoice(), "something typed"), true);
}

// ---- small pure helpers
{
  assert.equal(pickMimeType((t) => t === "audio/webm"), "audio/webm");
  assert.equal(pickMimeType((t) => true), "audio/webm;codecs=opus");
  assert.equal(pickMimeType((t) => t === "audio/mp4"), "audio/mp4");
  assert.equal(pickMimeType(() => false), ""); assert.equal(pickMimeType(undefined), "");
  assert.equal(pickMimeType(() => { throw new Error("x"); }), "");
  assert.equal(micErrorMessage({ name: "NotAllowedError" }), HINTS.denied);
  assert.equal(micErrorMessage({ name: "NotFoundError" }), HINTS.missing);
  assert.equal(micErrorMessage({ name: "NotReadableError" }), HINTS.busy);
  assert.equal(micErrorMessage(new Error("odd")), HINTS.failed);
  assert.equal(formatClock(0), "0:00"); assert.equal(formatClock(7.9), "0:07"); assert.equal(formatClock(120), "2:00");
  assert.equal(percentile([5, 1, 3, 2, 4], 50), 3); assert.equal(percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 90), 9); assert.equal(percentile([], 50), null);
  const summary = summariseTimings([{ stopToTranscriptMs: 400, uploadMs: 380, sendToFirstDeltaMs: null }, { stopToTranscriptMs: 600, uploadMs: 500, sendToFirstDeltaMs: 1200 }]);
  assert.equal(summary.transcriptions, 2); assert.equal(summary.stopToTranscriptMs.p50, 400); assert.equal(summary.stopToTranscriptMs.max, 600); assert.equal(summary.sendToFirstDeltaMs.p50, 1200);
}

// ---- the recorder, with a fake microphone, recorder, clock and timers
function world(options = {}) {
  const log = { marks: [], stopped: 0, uploads: [], states: [], transcripts: [] };
  const clock = { now: 0 };
  const timers = [];
  const track = { stop() { log.stopped += 1; }, onended: null };
  const stream = { getTracks: () => [track], getAudioTracks: () => [track] };
  class Recorder {
    static isTypeSupported(type) { return type === "audio/webm;codecs=opus"; }
    constructor(s, o) { this.state = "inactive"; this.mimeType = o && o.mimeType; Recorder.last = this; }
    start() { this.state = "recording"; setTimeout(() => this.ondataavailable && this.ondataavailable({ data: new Blob(["abc"], { type: this.mimeType }) }), 0); }
    stop() { this.state = "inactive"; setTimeout(() => { this.ondataavailable({ data: new Blob(["def"], { type: this.mimeType }) }); this.onstop(); }, 0); }
  }
  const env = {
    mediaDevices: { getUserMedia: options.getUserMedia || (async () => stream) },
    MediaRecorder: "MediaRecorder" in options ? options.MediaRecorder : Recorder, AudioContext: undefined, secure: options.secure !== false,
    now: () => clock.now,
    setTimeout: (fn, ms) => { timers.push({ fn, at: clock.now + ms, id: timers.length }); return timers.length - 1; },
    clearTimeout: (id) => { if (timers[id]) timers[id].cancelled = true; },
    mark: (name) => log.marks.push(name),
  };
  const transcribe = options.transcribe || (async (blob, signal) => { log.uploads.push({ blob, signal }); return { text: "Why does the sky look blue", seconds: 6 }; });
  const voice = createVoice({ env, transcribe, onChange: (s) => log.states.push(s.phase), onTranscript: (t) => log.transcripts.push(t) });
  const advance = (seconds) => { clock.now += seconds * 1000; for (const t of timers) if (!t.cancelled && !t.done && t.at <= clock.now) { t.done = true; t.fn(); } };
  const settle = () => new Promise((resolve) => setTimeout(resolve, 20));
  return { voice, log, advance, settle, track, Recorder, clock };
}

{ // tap, speak, tap: the transcript is delivered for review and the microphone is released
  const w = world();
  assert.equal(await w.voice.start(), true);
  assert.equal(w.voice.state.phase, "recording");
  assert.equal(w.Recorder.last.mimeType, "audio/webm;codecs=opus");
  w.advance(5); w.voice.stop();
  assert.equal(w.voice.state.phase, "transcribing");
  await w.settle();
  assert.equal(w.voice.state.phase, "review"); assert.equal(w.voice.state.transcript, "Why does the sky look blue");
  assert.deepEqual(w.log.transcripts, ["Why does the sky look blue"]);
  assert.equal(w.log.stopped, 1, "the microphone track is stopped");
  assert.equal(w.log.uploads[0].blob.type, "audio/webm;codecs=opus"); assert.equal(await w.log.uploads[0].blob.text(), "abcdef");
  assert.deepEqual(w.log.marks, ["record-stop", "upload-start", "transcript"]);
  assert.equal(timings.length, 1); assert.equal(timings[0].audioSeconds, 5);
  w.voice.sent(); assert.equal(w.voice.state.phase, "idle");
}

{ // a 0.5 s accidental tap: nothing is uploaded, the owner is told
  const w = world();
  await w.voice.start(); w.advance(0.5); w.voice.stop(); await w.settle();
  assert.equal(w.voice.state.phase, "idle"); assert.equal(w.voice.state.hint, HINTS.tooShort);
  assert.equal(w.log.uploads.length, 0); assert.equal(w.log.stopped, 1); assert.deepEqual(w.log.transcripts, []);
}

{ // Esc while recording: cancelled, nothing uploaded, microphone released
  const w = world();
  await w.voice.start(); w.advance(3); w.voice.cancel(); await w.settle();
  assert.equal(w.voice.state.phase, "idle"); assert.equal(w.voice.state.hint, HINTS.cancelled);
  assert.equal(w.log.uploads.length, 0); assert.equal(w.log.stopped >= 1, true);
}

{ // Esc while transcribing: the upload is aborted and a late answer is ignored
  let release; const gate = new Promise((resolve) => { release = resolve; });
  const w = world({ transcribe: async (blob, signal) => { w.log.uploads.push({ signal }); await gate; return { text: "late words", seconds: 5 }; } });
  await w.voice.start(); w.advance(4); w.voice.stop(); await w.settle();
  assert.equal(w.voice.state.phase, "transcribing");
  w.voice.cancel(); assert.equal(w.voice.state.phase, "idle"); assert.equal(w.log.uploads[0].signal.aborted, true);
  release(); await w.settle();
  assert.equal(w.voice.state.phase, "idle"); assert.deepEqual(w.log.transcripts, []);
}

{ // permission denied, no microphone, unsupported browser, insecure page
  let w = world({ getUserMedia: async () => { throw Object.assign(new Error("x"), { name: "NotAllowedError" }); } });
  assert.equal(await w.voice.start(), false); assert.equal(w.voice.state.phase, "idle"); assert.equal(w.voice.state.hint, HINTS.denied);
  w = world({ getUserMedia: async () => { throw Object.assign(new Error("x"), { name: "NotFoundError" }); } });
  await w.voice.start(); assert.equal(w.voice.state.hint, HINTS.missing);
  w = world({ MediaRecorder: undefined });
  assert.equal(voiceSupported({ secure: true, mediaDevices: { getUserMedia() {} }, MediaRecorder: undefined }), false);
  await w.voice.start(); assert.equal(w.voice.state.hint, HINTS.unsupported);
  w = world({ secure: false }); await w.voice.start(); assert.equal(w.voice.state.hint, HINTS.unsupported);
}

{ // the 120 s limit stops the recording by itself
  const w = world();
  await w.voice.start(); w.advance(119); assert.equal(w.voice.state.phase, "recording");
  w.advance(1.5); await w.settle();
  assert.equal(w.voice.state.phase, "review"); assert.equal(w.voice.state.hint, HINTS.limitDone);
  assert.equal(timings[timings.length - 1].audioSeconds, 120);
}

{ // the microphone is unplugged mid-recording: what was heard is kept if there is enough of it
  let w = world();
  await w.voice.start(); w.advance(4); w.track.onended(); assert.equal(w.voice.state.phase, "transcribing");
  assert.equal(w.voice.state.hint, HINTS.disconnectedPart);
  await w.settle(); assert.equal(w.voice.state.phase, "review"); assert.equal(w.voice.state.hint, HINTS.disconnectedDone);
  w = world();
  await w.voice.start(); w.advance(0.4); w.track.onended(); await w.settle();
  assert.equal(w.voice.state.phase, "idle"); assert.equal(w.voice.state.hint, HINTS.disconnected); assert.equal(w.log.uploads.length, 0);
}

{ // an empty transcript, and a failing upload, leave the text alone and say so
  let w = world({ transcribe: async () => ({ text: "", seconds: 6 }) });
  await w.voice.start(); w.advance(3); w.voice.stop(); await w.settle();
  assert.equal(w.voice.state.phase, "idle"); assert.equal(w.voice.state.hint, HINTS.empty); assert.deepEqual(w.log.transcripts, []);
  w = world({ transcribe: async () => { throw new Error("Groq's free tier is busy. Try again in about 8 seconds."); } });
  await w.voice.start(); w.advance(3); w.voice.stop(); await w.settle();
  assert.equal(w.voice.state.phase, "idle"); assert.match(w.voice.state.hint, /free tier is busy/);
}

{ // re-recording over a transcript: cancelling keeps the old one; a new one replaces it
  const w = world();
  await w.voice.start(); w.advance(3); w.voice.stop(); await w.settle();
  assert.equal(w.voice.state.phase, "review");
  await w.voice.start(); assert.equal(w.voice.state.phase, "recording"); w.voice.cancel();
  assert.equal(w.voice.state.phase, "review"); assert.equal(w.voice.state.transcript, "Why does the sky look blue");
  w.voice.edit("something else entirely, typed"); assert.equal(w.voice.state.phase, "idle");
  assert.equal(inputModeFor(w.voice.state, "something else entirely, typed"), "text");
}

{ // leaving the page mid-recording releases the microphone and sends nothing
  const w = world();
  await w.voice.start(); w.advance(2); w.voice.dispose(); await w.settle();
  assert.equal(w.log.stopped >= 1, true); assert.equal(w.log.uploads.length, 0);
}

console.log("ok");
"""


@pytest.mark.skipif(NODE is None, reason="Node.js is not installed")
def test_voice_state_machine_input_mode_and_recorder_in_node(tmp_path):
    (tmp_path / "js").mkdir()
    shutil.copy(STATIC_DIR / "js" / "voice.js", tmp_path / "js" / "voice.js")
    (tmp_path / "check.mjs").write_text(CHECK, encoding="utf-8")
    (tmp_path / "package.json").write_text('{"type": "module"}', encoding="utf-8")
    result = subprocess.run([NODE, "check.mjs"], cwd=tmp_path, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0 and result.stdout.strip() == "ok", result.stdout + result.stderr


def test_voice_files_are_wired_in_and_audio_is_never_stored_in_the_browser():
    root = STATIC_DIR / "js"
    discuss = (root / "discuss.js").read_text(encoding="utf-8")
    assert 'from "./voice-ui.js"' in discuss and 'from "./voice.js"' in discuss
    voice = (root / "voice.js").read_text(encoding="utf-8") + (root / "voice-ui.js").read_text(encoding="utf-8")
    code = re.sub(r"//[^\n]*", "", voice)
    assert not re.search(r"localStorage|sessionStorage|indexedDB|createObjectURL|URL\.createObjectURL", code)   # the recording is uploaded and dropped
    assert "voicedebug" in code and 'get("voicedebug") === "1"' in code                                          # the overlay is opt-in
    api = (root / "api.js").read_text(encoding="utf-8")
    assert '"/api/speech/transcribe"' in api and "body: blob" in api and "FormData" not in api                    # a raw body, not multipart
