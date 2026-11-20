"""M7: spoken replies in the web app (static/js/speak.js), run by Node with a fake voice server, audio player, browser voice and clock. No browser, no network."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which("node")
STATIC_DIR = Path(__file__).resolve().parents[1] / "src" / "pia" / "server" / "static"

TEXT_CHECK = r"""
import assert from "node:assert/strict";
import { CODE_NOTE, FORMULA_NOTE, MAX_CHARS, FIRST_CHARS, chunkText, speakable, splitSentences, unitsOf, classifyFailure, noticeFor } from "./js/speak.js";

const split = (text) => splitSentences(text);

// ---- sentence splitting: abbreviations, decimals, ellipses, initials
{
  assert.deepEqual(split("Use e.g. a heap here. It is fast."), ["Use e.g. a heap here.", "It is fast."]);
  assert.deepEqual(split("That is, i.e. the largest one. Next."), ["That is, i.e. the largest one.", "Next."]);
  assert.deepEqual(split("Dr. Smith agrees. Mr. Jones does not."), ["Dr. Smith agrees.", "Mr. Jones does not."]);
  assert.deepEqual(split("Smith et al. showed this in 2020. Later work agrees."), ["Smith et al. showed this in 2020.", "Later work agrees."]);
  assert.deepEqual(split("Smith et al. (2020) showed this. Next."), ["Smith et al. (2020) showed this.", "Next."]);
  assert.deepEqual(split("See Fig. 3 for details. Done."), ["See Fig. 3 for details.", "Done."]);
  assert.deepEqual(split("The value of pi is 3.14 and e is 2.718. That is all."), ["The value of pi is 3.14 and e is 2.718.", "That is all."]);
  assert.deepEqual(split("Version 2.5.1 shipped. Great."), ["Version 2.5.1 shipped.", "Great."]);
  assert.deepEqual(split("Well... that is odd. Really?! Yes."), ["Well... that is odd.", "Really?!", "Yes."]);
  assert.deepEqual(split("It ended... Then it began."), ["It ended...", "Then it began."]);
  assert.deepEqual(split("It is about… right."), ["It is about… right."]);
  assert.deepEqual(split("Written by J. R. R. Tolkien in 1954. Famous."), ["Written by J. R. R. Tolkien in 1954.", "Famous."]);
  assert.deepEqual(split("He said \"stop.\" Then he left."), ["He said \"stop.\"", "Then he left."]);
  assert.deepEqual(split("It works (see below). Then stops."), ["It works (see below).", "Then stops."]);
  assert.deepEqual(split("Apples, pears, etc. are fruit. Done."), ["Apples, pears, etc. are fruit.", "Done."]);
  assert.deepEqual(split("We tried many things, etc. The result was good."), ["We tried many things, etc.", "The result was good."]);
  assert.deepEqual(split("Why? Because. Okay"), ["Why?", "Because.", "Okay"]);
  assert.deepEqual(split(""), []);
  assert.deepEqual(split("   \n\n  "), []);
}

// ---- lists, headings, paragraphs
{
  const text = "Three things matter:\n\n- First, the mass.\n- Second the radius\n- Third, the spin.\n\n1. Measure it\n2. Then compare\n\n## A heading\n\nClosing words here.";
  assert.deepEqual(split(text), ["Three things matter:", "First, the mass.", "Second the radius", "Third, the spin.", "Measure it", "Then compare", "A heading.", "Closing words here."]);
  assert.deepEqual(split("One line wraps\nonto the next. Then ends."), ["One line wraps onto the next.", "Then ends."]);
  assert.deepEqual(split("Para one\n\nPara two"), ["Para one", "Para two"]);
  assert.deepEqual(split("> A quoted line. And more.\n\nAfter."), ["A quoted line.", "And more.", "After."]);
}

// ---- maths and code become spoken notes; nothing inside them is split or read
{
  assert.deepEqual(split("Then $E = mc^2. Y$ holds. Next."), ["Then " + FORMULA_NOTE + " holds.", "Next."]);
  assert.deepEqual(split("Here $x$ and $y$ are small."), ["Here " + FORMULA_NOTE + " are small."], "adjacent formulas read the note once");
  assert.deepEqual(split("Take \\(a + b\\) and \\[c\\] now."), ["Take " + FORMULA_NOTE + " now."]);
  assert.deepEqual(split("The energy is\n\n$$E = mc^2$$\n\nwhich is famous."), ["The energy is", FORMULA_NOTE, "which is famous."]);
  assert.deepEqual(split("$$\n\\int_0^1 x\\,dx\n$$"), [FORMULA_NOTE]);
  assert.deepEqual(split("Run:\n\n```python\nx = 1. 2. 3.\nprint(x)\n```\n\nThen look."), ["Run:", CODE_NOTE, "Then look."]);
  assert.deepEqual(split("Call `np.linalg.eig(A)` here."), ["Call " + CODE_NOTE + " here."]);
  assert.deepEqual(split("Call `sqrt` here."), ["Call sqrt here."], "a short plain word in backticks is read");
  assert.deepEqual(split("It costs $5 and $10. Fine."), ["It costs $5 and $10.", "Fine."], "currency is not maths");
  assert.deepEqual(split("The range $x \\in [0, 1]$ is small [2]."), ["The range " + FORMULA_NOTE + " is small."], "a bracket inside maths is not a citation");
  assert.deepEqual(split("An open $x + y that never closes."), ["An open $x + y that never closes."], "an unclosed dollar is just a dollar once the reply is final");
  assert.deepEqual(split("```js\nunclosed code"), [CODE_NOTE]);
}

// ---- speakable: what never reaches the voice
{
  assert.equal(speakable("Temperature falls [1] as mass grows [2, 3]."), "Temperature falls as mass grows.");
  assert.equal(speakable("Cited[1]. Next[2]."), "Cited. Next.");
  assert.equal(speakable("It is **very** *quite* _really_ true."), "It is very quite really true.");
  assert.equal(speakable("See [the paper](https://example.org/a?b=c) now."), "See the paper now.");
  assert.equal(speakable("Go to https://example.org/path?q=1 or www.example.com today."), "Go to or today.");
  assert.equal(speakable("snake_case stays"), "snake_case stays");
  assert.doesNotMatch(speakable("# Title\n\n> quote\n\n- item [4]"), /[#>\-\[\]]/);
  assert.equal(speakable("[3]"), "", "a marker alone has nothing to say");
  assert.equal(speakable("<b>bold</b> stays as text"), "<b>bold</b> stays as text");
}

// ---- prefix stability: the units of any prefix are the start of the units of the whole, so a streamed reply loses and repeats nothing
{
  const replies = [
    "Temperature is inversely proportional to mass, so $T = \\hbar c^3 / 8 \\pi G M k_B$ [1]. Smith et al. (2020) showed this, e.g. in Fig. 3, with 3.14 as a rough value [1, 2]. Dr. Jones disagrees... However, **the proof** is at https://example.com/x too.\n\nSteps:\n\n- First, run `np.eig(A)` now.\n- Then check 2. the value is 2.5.\n- Finally call `sqrt` once.\n\n$$E = mc^2$$\n\n```python\nx = 1. 2.\n```\n\nIt costs $5 and $10 in total. Last sentence without an end",
    "Well. $a.b$ then. [1] Here: \\(x. Y\\) done! Ok? Yes... No. 1. one\n2. two\n\n> q. r\n\n# H\n\nEnd.",
  ];
  for (const reply of replies) {
    const full = unitsOf(reply, true);
    assert.ok(full.length >= 5);
    let longest = 0;
    for (let n = 0; n <= reply.length; n += 1) {
      const part = unitsOf(reply.slice(0, n), false);
      for (let i = 0; i < part.length; i += 1) assert.equal(part[i], full[i], `prefix ${n}: unit ${i} changed`);
      assert.ok(part.length >= longest, "units never go away");
      longest = part.length;
    }
    assert.equal(unitsOf(reply, false).length <= full.length, true);
  }
}

// ---- chunking: at most 190 characters, the first piece at most 90, cut at a clause, nothing lost
{
  const long = "Temperature is inversely proportional to mass, so a smaller black hole is hotter, which is surprising because ordinary objects cool as they lose energy to their surroundings over a long time and for good reasons.";
  const pieces = chunkText(long, MAX_CHARS, FIRST_CHARS);
  assert.ok(pieces[0].length <= FIRST_CHARS && pieces[0].endsWith(","), "the first piece ends at a clause");
  assert.ok(pieces.every((piece) => piece.length <= MAX_CHARS));
  assert.equal(pieces.join(" "), long);
  assert.deepEqual(chunkText("Short one.", MAX_CHARS, FIRST_CHARS), ["Short one."]);
  assert.deepEqual(chunkText("", MAX_CHARS, FIRST_CHARS), []);
  const nine = "word ".repeat(80).trim();                       // 399 characters, no punctuation
  const cut = chunkText(nine, MAX_CHARS, FIRST_CHARS);
  assert.ok(cut[0].length <= FIRST_CHARS && cut.slice(1).every((piece) => piece.length <= MAX_CHARS) && cut.join(" ") === nine);
  const solid = "x".repeat(500);                                // no space at all: cut where it stands
  assert.deepEqual(chunkText(solid, 190).map((p) => p.length), [190, 190, 120]);
  const clause = "Alpha beta gamma delta epsilon zeta eta theta iota kappa lambda; mu nu xi omicron pi rho sigma tau upsilon phi chi psi omega and then more words follow here to pass the limit for sure.";
  assert.equal(chunkText(clause, 100)[0].endsWith(";"), true);
  assert.deepEqual(chunkText("A sentence of seventy or so characters that fits in ninety easily.", 190, 90).length, 1);
  assert.ok(chunkText("w ".repeat(150), 190).every((piece) => piece.length <= 190));
}

// ---- failures are classified for the fallback rules, and each has its own plain wording
{
  assert.deepEqual(classifyFailure({ status: 429, code: "speech_cap" }), { kind: "cap", code: "speech_cap" });
  assert.equal(classifyFailure({ status: 429, code: "rate_limited" }).kind, "failure");
  assert.equal(classifyFailure({ status: 503, code: "speech_terms_required" }).kind, "unavailable");
  assert.equal(classifyFailure({ status: 503, code: "speech_disabled" }).kind, "unavailable");
  assert.equal(classifyFailure({ status: 502, code: "speech_failed" }).kind, "failure");
  assert.equal(classifyFailure({ status: 0 }).kind, "failure");
  assert.equal(classifyFailure(new Error("x")).kind, "failure");
  assert.match(noticeFor("cap"), /rest of today/);
  assert.match(noticeFor("unavailable", "speech_terms_required"), /terms accepted in the Groq console/);
  assert.match(noticeFor("unavailable", "speech_disabled"), /switched off/);
  assert.match(noticeFor("failure"), /unavailable just now/);
  assert.match(noticeFor("novoice"), /no English voice/);
}
console.log("ok");
"""

QUEUE_CHECK = r"""
import assert from "node:assert/strict";
import { createSpeaker, newSession, speechTimings, summariseSpeech, deriveTiming } from "./js/speak.js";

const tick = async (times = 6) => { for (let i = 0; i < times; i += 1) await new Promise((resolve) => setImmediate(resolve)); };

// A world of fakes: a voice server whose answers the test controls, one audio element, the browser's voice, a clock, and the owner's notices.
function world(options = {}) {
  const log = { requests: [], toasts: [], states: [], spoken: [], revoked: [], created: [], capDay: null, timers: [] };
  const heard = [];   // what Groq's voice (the player) was asked to play, in order of starting
  const clock = { t: 1000 };
  const fetchSpeech = (text, { voice, signal }) => new Promise((resolve, reject) => {
    const entry = { text, voice, signal, settled: false, resolve: (v) => { if (!entry.settled) { entry.settled = true; resolve(v); } }, reject: (e) => { if (!entry.settled) { entry.settled = true; reject(e); } } };
    signal.addEventListener("abort", () => entry.reject(Object.assign(new Error("aborted"), { name: "AbortError" })));
    log.requests.push(entry);
  });
  const player = {
    current: null, paused: true, plays: [], stops: 0,
    play(url, { onPlaying } = {}) {
      return new Promise((resolve, reject) => { player.current = { url, onPlaying, resolve, reject }; player.paused = false; player.plays.push(url); });
    },
    begin() { heard.push(["groq", player.current.url.slice(5)]); player.current.onPlaying(); },
    end() { const c = player.current; player.current = null; c.resolve({ ended: true }); },
    break() { const c = player.current; player.current = null; c.reject(new Error("decode")); },
    stop() { player.stops += 1; player.paused = true; if (player.current) { const c = player.current; player.current = null; c.resolve({ stopped: true }); } return true; },
  };
  const browser = {
    voice: options.voice !== false, calls: [], pending: [], cancels: 0,
    ready: () => Promise.resolve(), hasVoice() { return browser.voice; },
    speak(text, { onStart }) { return new Promise((resolve) => { browser.calls.push(text); log.spoken.push(["browser", text]); onStart(); browser.pending.push(resolve); }); },
    endOne() { browser.pending.shift()(); },
    cancel() { browser.cancels += 1; for (const resolve of browser.pending.splice(0)) resolve(); },
    speaking: () => browser.pending.length > 0,
  };
  const session = newSession();
  const speaker = createSpeaker({
    fetchSpeech, player, browser, session, now: () => clock.t, mark: () => {},
    notify: (n) => log.toasts.push(n), onState: (s) => log.states.push(s),
    capStore: { get: () => log.capDay, set: (day) => { log.capDay = day; } }, today: () => "2026-11-20",
    makeUrl: (blob) => { const url = "blob:" + blob.text; log.created.push(url); return url; }, revoke: (url) => log.revoked.push(url),
    setTimer: (fn, ms) => { const id = log.timers.length; log.timers.push({ fn, ms, live: true }); return id; }, clearTimer: (id) => { if (log.timers[id]) log.timers[id].live = false; },
    keepText: true, ...(options.deps || {}),
  });
  const answer = (entry) => entry.resolve({ text: entry.text });
  const ahead = () => speaker.pieces.filter((p) => p.state === "fetching" || p.state === "ready").length;
  // plays the whole reply: every piece answered in order, played to its end, recording what each engine said
  const finishAll = async () => {
    for (let guard = 0; guard < 200; guard += 1) {
      await tick(3);
      assert.ok(ahead() <= 2, `at most two pieces ahead, saw ${ahead()}`);
      const open = log.requests.find((r) => !r.settled && !r.signal.aborted);
      if (open && options.autoAnswer !== false) { answer(open); continue; }
      if (player.current) { player.begin(); player.end(); continue; }
      if (browser.pending.length) { browser.endOne(); continue; }
      break;
    }
  };
  return { log, clock, fetchSpeech, player, browser, speaker, session, answer, ahead, finishAll, heard };
}

const REPLY = "Temperature is inversely proportional to mass, so small holes are hot. The second sentence follows here. A third one comes next, which is fine. And a fourth finishes the thought.";
const SENTENCES = ["Temperature is inversely proportional to mass, so small holes are hot.", "The second sentence follows here.", "A third one comes next, which is fine.", "And a fourth finishes the thought."];
const whole = (w) => [...w.heard, ...w.browser.calls.map((text) => ["browser", text])];

// ---- a reply spoken as it streams: in order, each once, two ahead at most, the first piece short
{
  const w = world();
  w.speaker.begin({ voice: "hannah", sentAt: 900 });
  for (let n = 10; n < REPLY.length; n += 17) { w.speaker.feed(REPLY.slice(0, n)); await tick(1); assert.ok(w.ahead() <= 2); }
  assert.ok(w.log.requests.every((r) => r.text.length <= 190));
  assert.ok(w.log.requests[0].text.length <= 90, "the first piece is short");
  assert.equal(w.log.requests.every((r) => r.voice === "hannah"), true);
  w.speaker.finish(REPLY);
  await w.finishAll();
  assert.deepEqual(w.heard.map((h) => h[1]), SENTENCES.flatMap((s) => (s.length <= 90 ? [s] : [s.slice(0, s.indexOf(",") + 1), s.slice(s.indexOf(",") + 2)])).filter(Boolean));
  assert.equal(w.heard.length, w.log.requests.length, "every piece requested was played once");
  assert.equal(w.browser.calls.length, 0);
  assert.equal(w.log.toasts.length, 0);
  assert.equal(w.speaker.speaking, false);
  assert.deepEqual(w.log.revoked.sort(), w.log.created.sort(), "every object URL was revoked");
  assert.equal(w.log.states.at(-1).speaking, false);
  assert.ok(w.log.states.some((s) => s.speaking && s.engine === "groq"));
}

// ---- at most two requests ahead, even when nothing has been answered yet
{
  const w = world();
  w.speaker.begin({ voice: "hannah" });
  w.speaker.finish("One. Two. Three. Four. Five. Six.");
  await tick();
  assert.equal(w.log.requests.length, 2, "the first two pieces only");
  w.answer(w.log.requests[0]); await tick();
  assert.equal(w.player.plays.length, 1, "the first piece is handed to the player as soon as it is ready");
  assert.equal(w.log.requests.length, 3, "and the request that freed up is the next piece's");
  assert.equal(w.ahead(), 2);
  w.answer(w.log.requests[1]); await tick();
  assert.equal(w.log.requests.length, 3, "a piece that is ready and waiting still counts as ahead");
  w.player.begin(); w.player.end(); await tick();
  assert.equal(w.log.requests.length, 4, "once it has played, the next is requested");
  assert.ok(w.ahead() <= 2);
}

// ---- the cap: from the piece that was refused onward the browser's voice reads, nothing skipped or repeated, one notice, remembered for the day
{
  const w = world();
  w.speaker.begin({ voice: "hannah" });
  w.speaker.finish("Alpha one is here. Bravo two is here. Charlie three is here. Delta four is here.");
  await tick();
  w.answer(w.log.requests[0]); await tick();                                       // piece 0 ready
  w.log.requests[1].reject(Object.assign(new Error("used up"), { status: 429, code: "speech_cap" })); await tick();   // piece 1 refused
  assert.deepEqual(w.log.toasts.map((t) => t.kind), ["cap"]);
  assert.equal(w.log.capDay, "2026-11-20");
  assert.equal(w.speaker.engine, "browser");
  w.player.begin(); w.player.end(); await tick();                                   // piece 0 still plays through Groq's voice
  await w.finishAll();
  assert.deepEqual(whole(w), [["groq", "Alpha one is here."], ["browser", "Bravo two is here."], ["browser", "Charlie three is here."], ["browser", "Delta four is here."]]);
  assert.equal(w.log.requests.length, 3, "no further request after the refusal (the third, already in flight, was aborted)");
  assert.equal(w.log.requests[2].signal.aborted, true);
  // the rest of the day: the next reply never asks Groq
  w.speaker.begin({ voice: "hannah" });
  w.speaker.finish("Echo five is here.");
  await w.finishAll();
  assert.equal(w.log.requests.length, 3);
  assert.deepEqual(w.browser.calls.at(-1), "Echo five is here.");
  assert.equal(w.log.toasts.length, 1, "told once");
  // a later day tries Groq again
  const next = world({ deps: { today: () => "2026-11-21" } });
  next.log.capDay = "2026-11-20";
  next.speaker.begin({ voice: "hannah" }); next.speaker.finish("Foxtrot six is here."); await tick();
  assert.equal(next.log.requests.length, 1);
}

// ---- a failure: the browser's voice finishes that reply, the next reply tries Groq again, one notice per page session
{
  const w = world();
  w.speaker.begin({ voice: "hannah" });
  w.speaker.finish("Alpha one is here. Bravo two is here. Charlie three is here.");
  await tick();
  w.log.requests[0].reject(Object.assign(new Error("down"), { status: 502, code: "speech_failed" })); await tick();
  assert.equal(w.log.requests[1].signal.aborted, true, "the pending request for a later piece was aborted");
  await w.finishAll();
  assert.deepEqual(whole(w), [["browser", "Alpha one is here."], ["browser", "Bravo two is here."], ["browser", "Charlie three is here."]]);
  assert.deepEqual(w.log.toasts.map((t) => t.kind), ["failure"]);
  assert.equal(w.log.capDay, null, "a failure is not the cap");
  w.speaker.begin({ voice: "hannah" });
  w.speaker.finish("Delta four is here.");
  await tick();
  assert.equal(w.log.requests.length, 3, "the next reply asks Groq again");
  w.log.requests[2].reject(Object.assign(new Error("down"), { status: 502 })); await tick();
  await w.finishAll();
  assert.equal(w.log.toasts.length, 1, "the notice shows once per page session");
  assert.deepEqual(w.browser.calls.at(-1), "Delta four is here.");
  assert.equal(w.speaker.session.unavailable, null);
}

// ---- a timeout is a failure; the model not being usable (terms, switched off) lasts until a reload
{
  const w = world();
  w.speaker.begin({ voice: "hannah" });
  w.speaker.finish("Alpha one is here. Bravo two is here.");
  await tick();
  const timer = w.log.timers.find((t) => t.live);
  assert.equal(timer.ms, 7000);
  timer.fn(); await tick();                                                          // nothing came back in time
  await w.finishAll();
  assert.deepEqual(whole(w).map((h) => h[0]), ["browser", "browser"]);
  assert.deepEqual(w.log.toasts.map((t) => t.kind), ["failure"]);

  const t = world();
  t.speaker.begin({ voice: "hannah" });
  t.speaker.finish("Alpha one is here. Bravo two is here.");
  await tick();
  t.log.requests[0].reject(Object.assign(new Error("x"), { status: 503, code: "speech_terms_required" })); await tick();
  await t.finishAll();
  assert.deepEqual(t.browser.calls, ["Alpha one is here.", "Bravo two is here."]);
  assert.equal(t.log.toasts.length, 1); assert.match(t.log.toasts[0].message, /terms accepted in the Groq console/);
  assert.equal(t.session.unavailable, "speech_terms_required");
  t.speaker.begin({ voice: "hannah" }); t.speaker.finish("Charlie three is here."); await t.finishAll();
  assert.equal(t.log.requests.length, 2, "never asked again until a reload");
  assert.equal(t.log.toasts.length, 1);
  assert.equal(t.browser.calls.at(-1), "Charlie three is here.");
}

// ---- choosing the browser voice never calls the server and never shows a notice
{
  const w = world();
  w.speaker.begin({ voice: "browser" });
  w.speaker.finish(REPLY);
  await w.finishAll();
  assert.equal(w.log.requests.length, 0); assert.equal(w.log.toasts.length, 0);
  assert.equal(w.browser.calls.length, 4);
}

// ---- Stop: pending requests are aborted, audio paused, the browser's voice cancelled, nothing queued plays afterwards, URLs revoked
{
  const w = world();
  w.speaker.begin({ voice: "hannah" });
  w.speaker.feed("Alpha one is here. Bravo two is here. Charlie three is here. Delta four");
  await tick();
  w.answer(w.log.requests[0]); await tick(); w.player.begin(); await tick();         // piece 0 is playing, piece 1 ready or fetching
  w.answer(w.log.requests[1]); await tick();
  const pending = w.log.requests.filter((r) => !r.settled);
  w.clock.t = 2000;
  const timing = w.speaker.stop({ reason: "esc", at: 1990 });
  assert.equal(w.player.paused, true); assert.equal(w.player.current, null);
  assert.ok(pending.every((r) => r.signal.aborted), "pending requests aborted");
  assert.equal(w.browser.cancels >= 1, true);
  assert.deepEqual(w.log.revoked.sort(), w.log.created.sort());
  assert.equal(timing.via, "esc"); assert.equal(timing.ms, 10);
  assert.equal(w.speaker.speaking, false);
  const requestsBefore = w.log.requests.length;
  w.speaker.feed("Alpha one is here. Bravo two is here. Charlie three is here. Delta four is here. More."); w.speaker.finish("x. y. z.");
  await tick();
  assert.equal(w.log.requests.length, requestsBefore, "text that keeps streaming after Stop is not spoken");
  assert.equal(w.player.plays.length, 1, "nothing queued plays afterwards");
  assert.equal(w.browser.calls.length, 0);
  assert.equal(w.log.states.at(-1).speaking, false);
  // a late answer for an aborted request changes nothing
  w.speaker.begin({ voice: "hannah" }); w.speaker.finish("Next one is here."); await tick();
  assert.equal(w.log.requests.length, requestsBefore + 1);
  w.answer(w.log.requests.at(-1)); await tick(); w.player.begin(); w.player.end(); await tick();
  assert.equal(w.player.plays.length, 2, "the next reply speaks again");
}

// ---- Stop while the browser's voice is speaking
{
  const w = world();
  w.speaker.begin({ voice: "browser" });
  w.speaker.finish("Alpha one is here. Bravo two is here.");
  await tick();
  assert.equal(w.browser.calls.length, 1);
  w.speaker.stop({ reason: "button" });
  await tick();
  assert.equal(w.browser.cancels >= 1, true); assert.equal(w.browser.calls.length, 1, "the second sentence never starts");
  assert.equal(w.speaker.speaking, false);
}

// ---- the audio breaking part-way: the browser's voice says that piece again, whole, then the rest (nothing skipped)
{
  const w = world();
  w.speaker.begin({ voice: "hannah" });
  w.speaker.finish("Alpha one is here. Bravo two is here. Charlie three is here.");
  await tick();
  w.answer(w.log.requests[0]); await tick();
  w.player.begin(); w.player.break(); await tick();
  await w.finishAll();
  assert.deepEqual(w.browser.calls, ["Alpha one is here.", "Bravo two is here.", "Charlie three is here."]);
  assert.deepEqual(w.log.toasts.map((t) => t.kind), ["failure"]);
}

// ---- no English voice: the reply stays text, one note, nothing spoken, the queue still finishes
{
  const w = world({ voice: false });
  w.speaker.begin({ voice: "browser" });
  w.speaker.finish("Alpha one is here. Bravo two is here.");
  await w.finishAll();
  assert.deepEqual(w.log.toasts.map((t) => t.kind), ["novoice"]);
  assert.equal(w.browser.calls.length, 0); assert.equal(w.speaker.speaking, false);
  w.speaker.begin({ voice: "browser" }); w.speaker.finish("Charlie three is here."); await w.finishAll();
  assert.equal(w.log.toasts.length, 1, "told once");
}

// ---- a failed reply speaks only whole sentences; a finished one speaks its tail
{
  const w = world();
  w.speaker.begin({ voice: "browser" });
  w.speaker.feed("Alpha one is here. Bravo two is half"); w.speaker.finish("Alpha one is here. Bravo two is half", { complete: false });
  await w.finishAll();
  assert.deepEqual(w.browser.calls, ["Alpha one is here."]);
  const v = world();
  v.speaker.begin({ voice: "browser" });
  v.speaker.finish("Alpha one is here. Bravo two is half");
  await v.finishAll();
  assert.deepEqual(v.browser.calls, ["Alpha one is here.", "Bravo two is half"]);
}

// ---- formulas, code, citations and links are never sent to any voice
{
  const w = world();
  w.speaker.begin({ voice: "browser" });
  w.speaker.finish("The energy is $E = mc^2$ [1]. See https://example.com/x for more.\n\n```python\nprint(1)\n```\n\nCall `np.eig(A)` now [2, 3].");
  await w.finishAll();
  assert.deepEqual(w.browser.calls, ["The energy is (see the formula on screen).", "See for more.", "(see the code on screen)", "Call (see the code on screen) now."]);
}

// ---- timings: the 9.1 numbers are recorded for the reply
{
  const w = world();
  w.clock.t = 100;
  w.speaker.begin({ voice: "hannah", sentAt: 100 });
  w.clock.t = 400; w.speaker.feed("Alpha one is here. Bravo");
  w.clock.t = 450; await tick(); w.answer(w.log.requests[0]); await tick();
  w.clock.t = 900; w.player.begin(); await tick();
  w.clock.t = 1500; w.player.end(); await tick();
  w.speaker.stop({ reason: "button", at: 1600 });
  const t = deriveTiming(speechTimings.at(-1));
  assert.equal(t.replyToVoiceMs, 800); assert.equal(t.firstSentenceToAudioMs, 500);
  assert.equal(t.pieces[0].requestAt, 400); assert.equal(t.pieces[0].playingAt, 900); assert.equal(t.pieces[0].endedAt, 1500);
  assert.equal(t.pieces[0].text, "Alpha one is here.");
  assert.equal(t.stops.length, 1);
  const summary = summariseSpeech(speechTimings);
  assert.equal(summary.replies, speechTimings.length); assert.equal(summary.replyToVoiceMs.max !== null, true);
}

console.log("ok");
"""


def run_node(tmp_path: Path, check: str) -> str:
    (tmp_path / "js").mkdir()
    (tmp_path / "vendor" / "katex").mkdir(parents=True)
    for name in ("speak.js", "markup.js"):
        shutil.copy(STATIC_DIR / "js" / name, tmp_path / "js" / name)
    shutil.copy(STATIC_DIR / "vendor" / "preact-htm.js", tmp_path / "vendor" / "preact-htm.js")
    (tmp_path / "check.mjs").write_text(check, encoding="utf-8")
    (tmp_path / "package.json").write_text('{"type": "module"}', encoding="utf-8")
    result = subprocess.run([NODE, "check.mjs"], cwd=tmp_path, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0 and result.stdout.strip() == "ok", result.stdout + result.stderr
    return result.stdout


@pytest.mark.skipif(NODE is None, reason="Node.js is not installed")
def test_sentence_splitting_speakable_and_chunking_in_node(tmp_path):
    run_node(tmp_path, TEXT_CHECK)


@pytest.mark.skipif(NODE is None, reason="Node.js is not installed")
def test_the_speech_queue_with_a_fake_player_and_fake_voice_server_in_node(tmp_path):
    run_node(tmp_path, QUEUE_CHECK)


def test_spoken_reply_files_are_wired_in_and_audio_urls_and_the_cap_day_are_the_only_things_remembered():
    root = STATIC_DIR / "js"
    discuss = (root / "discuss.js").read_text(encoding="utf-8")
    assert 'from "./speak-ui.js"' in discuss and "speaker.begin" in discuss and "speaker.feed" in discuss and "speaker.finish" in discuss
    assert '"esc"' in discuss and '"record"' in discuss and '"stop-button"' in discuss          # Esc, a new recording and the composer's Stop all stop the voice
    ui = (root / "speak-ui.js").read_text(encoding="utf-8")
    code = re.sub(r"//[^\n]*", "", ui)
    assert "pia.browserVoice" in code and "pia.speechCapDay" in code
    assert "indexedDB" not in code and "sessionStorage" not in code and "innerHTML" not in code
    api = (root / "api.js").read_text(encoding="utf-8")
    assert '"/api/speech/speak"' in api and "response.blob()" in api
    speak = re.sub(r"/\*.*?\*/", "", re.sub(r"//[^\n]*", "", (root / "speak.js").read_text(encoding="utf-8")), flags=re.S)
    assert "localStorage" not in speak and "document." not in speak and "Audio(" not in speak       # the queue itself touches no page API: everything is injected
    assert "speechSynthesis" not in speak
    manage = (root / "manage.js").read_text(encoding="utf-8")
    assert "speak_default" in manage and "Preview" in manage and "usage.speech_cap_usd" in manage
