// Spoken replies (SPEC 5.11, F22-F24): turning a streamed reply into short pieces of speech, and the queue that plays them.
//
// Everything here is plain logic with its collaborators passed in (the speech request, the audio player, the browser's voice, the clock), so Node
// tests it with fakes. The page's own pieces (the audio element, speechSynthesis, toasts) are wired in speak-ui.js.
//
//   unitsOf(text, final)   the sentences of a reply that are complete so far, ready to be spoken: no [n], Markdown or URLs, maths and code replaced
//                          by a spoken note. PREFIX-STABLE: unitsOf(prefix) is always the start of unitsOf(longer text), which is what lets the
//                          queue speak a reply while it is still being written without losing or repeating a sentence.
//   chunkText(...)         a sentence cut into pieces the voice accepts (at most 190 characters; the first piece of a reply at most 90)
//   createSpeaker(...)     the queue: fetch at most two pieces ahead, play one at a time, stop at once, and fall back to the browser's voice
import { inlineMathEnd, parseBlocks } from "./markup.js";

export const FORMULA_NOTE = "(see the formula on screen)";
export const CODE_NOTE = "(see the code on screen)";
export const MAX_CHARS = 190;        // the most characters one request may carry (Groq's limit is 200)
export const FIRST_CHARS = 90;       // the first piece of a reply is shorter so the first audio arrives sooner
export const MAX_AHEAD = 2;          // pieces fetched or being fetched but not yet playing
export const REQUEST_TIMEOUT_MS = 7000;  // a safety net over the server's own 4 s first-byte allowance

const FORMULA = "";            // stand-ins for maths and code while the text is split, so nothing inside them is read as a sentence end
const CODE = "";
const SPOKEN_CODE = /^[\w .'-]{1,24}$/;   // a short plain word in `backticks` is read; anything else is "see the code"

// ---------------------------------------------------------------------------------------------------------------------
// Text to spoken units

const TERMINATORS = ".?!…";
const CLOSERS = "\"'”’)]";
const NEVER_ENDS = new Set(["dr", "mr", "mrs", "ms", "prof", "sr", "jr", "st", "vs", "cf", "fig", "figs", "eq", "eqs", "sec", "vol", "ch", "pp", "e.g", "i.e",
  "viz", "inc", "ltd", "dept", "univ", "ref", "refs", "resp", "approx"]);
const MAY_END = new Set(["al", "etc", "u.s", "u.k", "a.m", "p.m", "ph.d"]);   // an abbreviation that can also end a sentence: only before a capital letter
const INLINE_MATH_MAX = 600;
const isUpper = (ch) => /\p{Lu}/u.test(ch) || ch === FORMULA || ch === CODE;

// Like markup.js's inlineMathEnd, but says "not yet" when the text ends before the formula could be told from currency: { end } | { pending } | null.
function mathScan(src, at, final) {
  const after = src[at + 1];
  if (after === undefined) return final ? null : { pending: true };
  if (/\s/.test(after) || after === "$") return null;
  if (at > 0 && /[A-Za-z0-9]/.test(src[at - 1])) return null;
  for (let k = at + 1; k < src.length && k - at <= INLINE_MATH_MAX; k += 1) {
    if (src[k] === "\\") { k += 1; continue; }
    if (src[k] === "\n" && src[k + 1] === "\n") return null;
    if (src[k] !== "$") continue;
    if (/\s/.test(src[k - 1])) return null;
    if (k + 1 >= src.length && !final) return { pending: true };
    if (/\d/.test(src[k + 1] || "")) return null;
    return { end: k };
  }
  return final || src.length - at > INLINE_MATH_MAX ? null : { pending: true };
}

/**
 * Replaces formulas and code spans with stand-ins and unescapes `\*`. Returns { text, held }: `held` is true when an opening `$`, backtick or `\(` has
 * no closing yet (and the text is not final): `text` is then only what came before it, because what follows cannot be spoken until it is known.
 */
function protect(src, final) {
  let out = "";
  let at = 0;
  while (at < src.length) {
    const ch = src[at];
    if (ch === "\\") {
      const next = src[at + 1];
      if (next === "(" || next === "[") {
        const close = src.indexOf(next === "(" ? "\\)" : "\\]", at + 2);
        if (close > at + 2) { out += FORMULA; at = close + 2; continue; }
        if (close < 0 && !final) return { text: out, held: true };
      }
      if (next && "\\`*_$[]".includes(next)) { out += next; at += 2; continue; }
      out += ch; at += 1;
      continue;
    }
    if (ch === "`") {
      let run = 1;
      while (src[at + run] === "`") run += 1;
      const end = src.indexOf("`".repeat(run), at + run);
      if (end > 0) {
        const body = src.slice(at + run, end).trim();
        out += SPOKEN_CODE.test(body) ? body : CODE;
        at = end + run;
      } else if (!final) return { text: out, held: true };
      else { at += run; }
      continue;
    }
    if (ch === "$") {
      if (src[at + 1] === "$") {
        const close = src.indexOf("$$", at + 2);
        if (close > at + 2) { out += FORMULA; at = close + 2; continue; }
        if (close < 0 && !final) return { text: out, held: true };
        out += "$$"; at += 2;
        continue;
      }
      const scan = mathScan(src, at, final);
      if (scan && scan.pending) return { text: out, held: true };
      if (scan && scan.end > 0) { out += FORMULA; at = scan.end + 1; continue; }
      out += ch; at += 1;
      continue;
    }
    out += ch; at += 1;
  }
  return { text: out, held: false };
}

const MARKER = /\s*\[\d{1,3}(?:\s*,\s*\d{1,3})*\]/g;          // a citation marker, with the space before it
const PARTIAL_MARKER = /\s*\[[\d\s,]*$/;                       // "[1" at the end of text that is still arriving

/** Prose with no markers, links, Markdown emphasis or stray symbols, on one line. The stand-ins for maths and code are kept. */
function plain(text, final) {
  let s = text.replace(/\s*\n\s*/g, " ");
  if (!final) s = s.replace(PARTIAL_MARKER, "");
  s = s.replace(MARKER, "");
  s = s.replace(/\[([^\]]+)\]\((?:[^)\s]*)\)/g, "$1");          // [text](url) -> text
  s = s.replace(/\b(?:https?:\/\/|www\.)\S+/gi, "");
  s = s.replace(/(\*\*|__)(.+?)\1/g, "$2");
  s = s.replace(/(^|[\s(])[*_](\S[^*_]*?)[*_](?=[\s).,;:!?]|$)/g, "$1$2");
  s = s.replace(/[*]+/g, "").replace(/(^|\s)_+(?=\S)|(?<=\S)_+(?=\s|$|[.,;:!?)])/g, "$1").replace(/\s+/g, " ");
  s = s.replace(/\s+([.,;:!?])/g, "$1");
  return s.trim();
}

function endsHere(run, before, next) {
  if (/[?!]/.test(run)) return true;
  if (run.length > 1 || run.includes("…")) return isUpper(next);   // an ellipsis ends a sentence only before a capital
  const word = (before.match(/([\p{L}][\p{L}.]*)$/u) || [])[1];
  const lower = word ? word.toLowerCase() : "";
  if (NEVER_ENDS.has(lower)) return false;
  if (MAY_END.has(lower)) return isUpper(next);
  if (/(^|[\s(])\p{Lu}$/u.test(before)) return false;                // "J. Smith": an initial
  return !/\p{Ll}/u.test(next);                                      // a lower-case word after the full stop continues the sentence
}

/** The complete sentences of one line of prose. When `closed` the unfinished tail is a sentence too. */
function scanSentences(text, closed) {
  const out = [];
  let start = 0;
  let i = 0;
  while (i < text.length) {
    if (!TERMINATORS.includes(text[i])) { i += 1; continue; }
    let j = i;
    while (j < text.length && TERMINATORS.includes(text[j])) j += 1;
    let k = j;
    while (k < text.length && CLOSERS.includes(text[k])) k += 1;
    if (k >= text.length) break;                                     // the text ends here: undecided until more arrives
    if (!/\s/.test(text[k])) { i = k; continue; }                    // "3.14", "e.g.x": not a sentence end
    let m = k;
    while (m < text.length && /\s/.test(text[m])) m += 1;
    if (m >= text.length) break;
    if (endsHere(text.slice(i, j), text.slice(start, i), text[m])) {
      out.push(text.slice(start, k).trim());
      start = m;
      i = m;
    } else i = k;
  }
  const rest = text.slice(start).trim();
  if (closed && rest) out.push(rest);
  return out;
}

/** A finished sentence as it will be spoken: the stand-ins become their spoken notes, repeats are folded, and a sentence with nothing to say is dropped. */
function finishUnit(sentence) {
  let s = sentence;
  for (const mark of [FORMULA, CODE]) {
    const again = new RegExp(`${mark}(?:[\\s,;=+\\-−–×·]|and|or)*${mark}`, "g");
    let previous;
    do { previous = s; s = s.replace(again, mark); } while (s !== previous);
  }
  s = s.replaceAll(FORMULA, FORMULA_NOTE).replaceAll(CODE, CODE_NOTE).replace(/\s+/g, " ").replace(/\s+([.,;:!?])/g, "$1").trim();
  return /[\p{L}\p{N}]/u.test(s) ? s : "";
}

/** The sentences of one paragraph or list item: [units, complete] where `complete` says the whole text was consumed (nothing is being held back). */
function sentencesOf(text, closed) {
  const { text: shielded, held } = protect(text, closed);
  const sentences = scanSentences(plain(shielded, closed), closed && !held);
  return [sentences.map(finishUnit).filter(Boolean), closed && !held];
}

function listItems(node, out = []) {
  for (const item of node.items) {
    out.push(item.text);
    if (item.children) listItems(item.children, out);
  }
  return out;
}

/**
 * The spoken units of `text` so far: its complete sentences, in order. With `final` (the reply has ended) the unfinished tail counts too. Each paragraph,
 * heading and list item ends a sentence; a code block or display formula is one unit, its spoken note. Prefix-stable (see the top of this file).
 */
export function unitsOf(text, final = false) {
  const out = [];
  const walk = (blocks, closedAll) => {
    for (let index = 0; index < blocks.length; index += 1) {
      const block = blocks[index];
      const closed = closedAll || index < blocks.length - 1;
      if (block.t === "code") {
        if (block.open && !closed) return false;
        out.push(CODE_NOTE);
      } else if (block.t === "math") {
        out.push(FORMULA_NOTE);
      } else if (block.t === "h" || block.t === "p") {
        const [units, complete] = sentencesOf(block.text, closed);
        out.push(...units.map((unit) => (block.t === "h" && !/[.?!…]$/.test(unit) ? unit + "." : unit)));
        if (!complete) return false;
      } else if (block.t === "quote") {
        if (walk(block.blocks, closed) === false) return false;
      } else if (block.t === "ul" || block.t === "ol") {
        const items = listItems(block);
        for (let at = 0; at < items.length; at += 1) {
          const [units, complete] = sentencesOf(items[at], closed || at < items.length - 1);
          out.push(...units);
          if (!complete) return false;
        }
      }
    }
    return true;
  };
  walk(parseBlocks(text), final);
  return out;
}

/** What is spoken for one stretch of text, as one string. The same cleaning as `unitsOf`, for a single sentence. */
export function speakable(text) {
  return unitsOf(String(text || ""), true).join(" ");
}

/** The complete sentences of `text` (every one, tail included): `unitsOf` for a finished text. */
export function splitSentences(text) {
  return unitsOf(String(text || ""), true);
}

// ---------------------------------------------------------------------------------------------------------------------
// Chunking

const CONJUNCTION = /\s(?=(?:and|but|which|because|so|while|whereas|although|since|then|or|that|when|where)\s)/g;

function breakPoint(text, max) {
  const window = text.slice(0, max + 1);
  const floor = Math.max(12, Math.floor(max * 0.3));
  let best = -1;
  for (let at = max; at >= floor; at -= 1) {                          // the last clause break (after , ; : or a dash) that fits
    if (window[at] === " " && ",;:—–".includes(window[at - 1])) { best = at; break; }
  }
  if (best < 0) {                                                     // then the last place a conjunction starts a clause
    for (const match of window.matchAll(CONJUNCTION)) if (match.index >= floor && match.index <= max) best = match.index;
  }
  if (best < 0) best = window.lastIndexOf(" ", max);                  // then any space
  return best >= floor ? best : max;                                  // a single word longer than the limit is cut where it stands
}

/** `text` as pieces of at most `limit` characters, cut at clause boundaries where there is one; the first piece at most `firstLimit` when given. */
export function chunkText(text, limit = MAX_CHARS, firstLimit = null) {
  const pieces = [];
  let rest = String(text || "").replace(/\s+/g, " ").trim();
  let max = firstLimit || limit;
  while (rest.length > max) {
    const cut = breakPoint(rest, max);
    const head = rest.slice(0, cut).trim();
    if (head) pieces.push(head);
    rest = rest.slice(cut).trim();
    max = limit;
  }
  if (rest) pieces.push(rest);
  return pieces;
}

// ---------------------------------------------------------------------------------------------------------------------
// Rules for falling back, and what the owner is told

export const NOTICES = {
  cap: "Using your browser's voice for the rest of today (PIA's daily voice allowance is used up).",
  terms: "Groq's voice needs its terms accepted in the Groq console, so your browser's voice reads until you reload this page.",
  disabled: "PIA's own voice is switched off, so your browser's voice reads until you reload this page.",
  unavailable: "PIA's own voice cannot be used here, so your browser's voice reads until you reload this page.",
  failure: "PIA's voice is unavailable just now, so your browser's voice is reading.",
  novoice: "Your browser has no English voice, so replies cannot be read aloud here. The text is unaffected.",
};

/** Why a speech request failed, as the queue needs it: "cap" (the day's allowance), "unavailable" (not usable until reload; `code` says why) or "failure". */
export function classifyFailure(error) {
  const status = error && error.status;
  const code = (error && error.code) || "";
  if (status === 429 && code === "speech_cap") return { kind: "cap", code };
  if (status === 503) return { kind: "unavailable", code };
  return { kind: "failure", code };
}

/** The notice for a kind of fallback (a 503's own code picks the wording). */
export function noticeFor(kind, code = "") {
  if (kind === "unavailable") return code === "speech_terms_required" ? NOTICES.terms : code === "speech_disabled" ? NOTICES.disabled : NOTICES.unavailable;
  return NOTICES[kind] || NOTICES.failure;
}

// ---------------------------------------------------------------------------------------------------------------------
// Timings (SPEC 9.1)

export const speechTimings = [];     // one entry per spoken reply, newest last
const MARK_PREFIX = "voice:";

export function speechMark(name, env = globalThis) {
  try { env.performance.mark(MARK_PREFIX + name); } catch { /* the performance API is optional */ }
}

const nearest = (values, p) => {
  const sorted = values.filter((v) => Number.isFinite(v)).sort((a, b) => a - b);
  return sorted.length === 0 ? null : sorted[Math.max(0, Math.min(sorted.length - 1, Math.ceil((p / 100) * sorted.length) - 1))];
};
const round = (v) => (v === null || v === undefined ? null : Math.round(v));

/** The 9.1 numbers for one reply: send to first audio, first sentence complete to first audio (milliseconds, null when not measurable). */
export function deriveTiming(t) {
  const span = (from, to) => (Number.isFinite(from) && Number.isFinite(to) ? Math.round((to - from) * 10) / 10 : null);
  return { ...t, replyToVoiceMs: span(t.sendAt, t.firstPlayingAt), firstSentenceToAudioMs: span(t.firstSentenceAt, t.firstPlayingAt) };
}

/** p50/p90/max of the 9.1 speech measurements over `entries` (for the browser voice and the Groq voice alike; each piece says which it was). */
export function summariseSpeech(raw) {
  const entries = raw.map(deriveTiming);
  const replyToVoice = entries.map((e) => e.replyToVoiceMs);
  const firstSentence = entries.map((e) => e.firstSentenceToAudioMs);
  const gaps = entries.flatMap((e) => e.gapsMs);
  const stops = entries.flatMap((e) => e.stops.map((s) => s.ms));
  const stat = (values) => ({ n: values.filter((v) => Number.isFinite(v)).length, p50: round(nearest(values, 50)), p90: round(nearest(values, 90)), max: round(nearest(values, 100)) });
  return { replies: entries.length, replyToVoiceMs: stat(replyToVoice), firstSentenceToAudioMs: stat(firstSentence), gapMs: stat(gaps), stopMs: stat(stops) };
}

// ---------------------------------------------------------------------------------------------------------------------
// The queue

const localDate = (clock = new Date()) => `${clock.getFullYear()}-${String(clock.getMonth() + 1).padStart(2, "0")}-${String(clock.getDate()).padStart(2, "0")}`;

/** What the speaker remembers across replies for as long as the page lives: which notices were shown, and whether Groq's voice is out of use until a reload. */
export function newSession() {
  return { unavailable: null, told: new Set() };
}

/**
 * The speech queue. Collaborators (all injected):
 *   fetchSpeech(text, { voice, signal })  -> Promise<Blob>; rejects with an error carrying `status` and `code` (see classifyFailure)
 *   player { play(url, { onPlaying }) -> Promise<{ ended } | { stopped }>, stop() }      one audio element's worth of playback
 *   browser { hasVoice(), speak(text, { onStart }) -> Promise, cancel(), speaking() }     the browser's own voice (speechSynthesis)
 *   notify({ kind, code, message })       the owner is told (a toast); called at most once per rule
 *   onState({ speaking, engine })         the page's "Speaking · Stop" control follows this
 *   capStore { get(), set(date) }         the day Groq's allowance ran out, remembered across page loads
 */
export function createSpeaker(deps) {
  const {
    fetchSpeech, player, browser, notify = () => {}, onState = () => {}, now = () => globalThis.performance.now(), mark = speechMark,
    capStore = { get: () => null, set: () => {} }, today = () => localDate(), session = newSession(),
    chunkChars = MAX_CHARS, firstChars = FIRST_CHARS, maxAhead = MAX_AHEAD, requestTimeoutMs = REQUEST_TIMEOUT_MS,
    revoke = (url) => { try { URL.revokeObjectURL(url); } catch { /* not a real object URL (a test) */ } },
    makeUrl = (blob) => URL.createObjectURL(blob), setTimer = (fn, ms) => setTimeout(fn, ms), clearTimer = (id) => clearTimeout(id), keepText = false,
  } = deps;

  let reply = null;
  let generation = 0;
  let lastEmitted = "";

  const emit = () => {
    const live = reply && !reply.stopped && !reply.done;
    const engine = live ? (reply.switchAt !== null || reply.engine === "browser" ? "browser" : "groq") : "";
    const speaking = Boolean(live && reply.pieces.length > 0);
    const key = `${speaking}:${engine}`;
    if (key !== lastEmitted) { lastEmitted = key; onState({ speaking, engine }); }
  };

  const tell = (kind, code = "") => {
    const rule = kind === "unavailable" ? "unavailable" : kind;   // one notice per rule
    if (session.told.has(rule)) return;
    session.told.add(rule);
    notify({ kind, code, message: noticeFor(kind, code) });
  };

  const engineFor = (piece) => (reply.engine === "browser" || (reply.switchAt !== null && piece.index >= reply.switchAt) ? "browser" : "groq");

  const finishIfDone = () => {
    if (reply && reply.textDone && reply.cursor >= reply.pieces.length && !reply.stopped && !reply.done) {
      reply.done = true;
      reply.timing.endedAt = now();
      emit();
    }
  };

  const drop = (piece) => {
    if (piece.controller) { piece.controller.abort(); piece.controller = null; }
    if (piece.timer) { clearTimer(piece.timer); piece.timer = null; }
    if (piece.url) { revoke(piece.url); piece.url = null; }
  };

  // ---- Groq's voice: requests ----
  const schedule = () => {
    if (!reply || reply.stopped) return;
    let ahead = reply.pieces.filter((p) => p.state === "fetching" || p.state === "ready").length;
    for (const piece of reply.pieces) {
      if (ahead >= maxAhead) break;
      if (piece.state !== "queued" || piece.index < reply.cursor || engineFor(piece) !== "groq") continue;
      request(piece);
      ahead += 1;
    }
  };

  const request = (piece) => {
    const mine = reply;
    const controller = new AbortController();
    piece.controller = controller;
    piece.state = "fetching";
    piece.requestAt = now();
    piece.record.requestAt = Math.round(piece.requestAt);
    if (!mine.timing.firstRequestAt) { mine.timing.firstRequestAt = piece.requestAt; mark("first-speech-request"); }
    piece.timer = setTimer(() => { piece.timedOut = true; controller.abort(); }, requestTimeoutMs);
    Promise.resolve().then(() => fetchSpeech(piece.text, { voice: mine.voice, signal: controller.signal })).then((blob) => {
      if (reply !== mine || mine.stopped || piece.state !== "fetching") return;
      clearTimer(piece.timer); piece.timer = null; piece.controller = null;
      piece.url = makeUrl(blob);
      piece.state = "ready";
      piece.readyAt = now();
      advance();
      schedule();
    }, (error) => {
      if (reply !== mine || mine.stopped || piece.state !== "fetching") return;
      if (error && error.name === "AbortError" && !piece.timedOut) return;
      clearTimer(piece.timer); piece.timer = null; piece.controller = null;
      fail(piece, piece.timedOut ? { status: 0, code: "timeout" } : error);
    });
  };

  // Groq's voice failed for `piece`: it and everything after it is read by the browser's voice, in the same reply.
  const fail = (piece, error) => {
    const { kind, code } = classifyFailure(error);
    if (kind === "cap") { try { capStore.set(today()); } catch { /* storage is optional */ } }
    if (kind === "unavailable") session.unavailable = code || "unavailable";
    reply.timing.fallbacks.push({ kind, code, atPiece: piece.index, at: Math.round(now()) });
    if (reply.switchAt === null || piece.index < reply.switchAt) reply.switchAt = piece.index;
    for (const later of reply.pieces) {
      if (later.index >= reply.switchAt && (later.state === "fetching" || later.state === "ready")) { drop(later); later.state = "queued"; }
    }
    emit();
    tell(kind, code);
    advance();
  };

  // ---- playing, one piece at a time ----
  const played = (piece) => {
    piece.state = "done";
    piece.endedAt = now();
    piece.record.endedAt = Math.round(piece.endedAt);
    mark(`sentence-${piece.index + 1}-ended`);
    reply.cursor = piece.index + 1;
    reply.playing = null;
    advance();
    schedule();
    finishIfDone();
    emit();
  };

  const started = (piece, engine) => {
    piece.playingAt = now();
    piece.record.engine = engine;
    piece.record.playingAt = Math.round(piece.playingAt);
    const timing = reply.timing;
    mark(`sentence-${piece.index + 1}-playing`);
    if (!timing.firstPlayingAt) { timing.firstPlayingAt = piece.playingAt; mark("first-playing"); }
    const before = reply.pieces[piece.index - 1];
    if (before && before.endedAt) timing.gapsMs.push(Math.round((piece.playingAt - before.endedAt) * 10) / 10);
  };

  const advance = () => {
    if (!reply || reply.stopped || reply.playing) return;
    const piece = reply.pieces[reply.cursor];
    if (!piece || piece.state === "done" || piece.state === "playing") return;
    const mine = reply;
    if (engineFor(piece) === "groq") {
      if (piece.state !== "ready") return;
      reply.playing = piece;
      piece.state = "playing";
      player.play(piece.url, { onPlaying: () => { if (reply === mine && !mine.stopped) started(piece, "groq"); } }).then((result) => {
        if (reply !== mine || mine.stopped || (result && result.stopped)) return;
        revoke(piece.url); piece.url = null;
        played(piece);
      }, () => {
        if (reply !== mine || mine.stopped) return;
        mine.playing = null;
        if (piece.url) { revoke(piece.url); piece.url = null; }
        piece.state = "queued";   // a piece that broke off is said again, whole, by the browser's voice rather than left unfinished
        fail(piece, { status: 0, code: "playback" });
      });
      return;
    }
    // the browser's voice
    reply.playing = piece;
    piece.state = "playing";
    Promise.resolve(browser && browser.ready ? browser.ready() : null).then(() => {
      if (reply !== mine || mine.stopped) return;
      if (!browser || !browser.hasVoice()) {   // no English voice here: the reply stays text, the owner is told once, and the pieces are passed over
        tell("novoice");
        piece.state = "done"; mine.cursor = piece.index + 1; mine.playing = null;
        advance(); finishIfDone(); emit();
        return;
      }
      return Promise.resolve(browser.speak(piece.text, { onStart: () => { if (reply === mine && !mine.stopped) started(piece, "browser"); } })).then(() => {
        if (reply !== mine || mine.stopped) return;
        played(piece);
      }, () => {
        if (reply !== mine || mine.stopped) return;
        played(piece);   // a piece the browser could not say is passed over, never repeated
      });
    });
  };

  // ---- the owner's side ----
  const addPieces = (units) => {
    for (const unit of units) {
      const first = reply.pieces.length === 0;
      if (first) { reply.timing.firstSentenceAt = now(); mark("first-sentence"); }
      chunkText(unit, chunkChars, first ? firstChars : null).forEach((text, at) => {
        const record = { index: reply.pieces.length, sentence: reply.unitCount, part: at, chars: text.length, engine: null, requestAt: null, playingAt: null, endedAt: null };
        if (keepText) record.text = text;
        reply.timing.pieces.push(record);
        reply.pieces.push({ index: record.index, text, state: "queued", record, controller: null, url: null });
      });
      reply.unitCount += 1;
    }
  };

  const take = (text, final) => {
    const units = unitsOf(text, final);
    if (units.length > reply.unitCount) addPieces(units.slice(reply.unitCount));
  };

  return {
    /** Start a reply. `voice` is the Groq voice's name or "browser"; `sentAt` is when the owner sent the message (performance.now()). */
    begin({ voice = "hannah", sentAt = null } = {}) {
      this.stop({ quiet: true });
      generation += 1;
      const capped = (() => { try { return capStore.get() === today(); } catch { return false; } })();
      const engine = voice === "browser" || capped || session.unavailable ? "browser" : "groq";
      reply = { id: generation, voice, engine, switchAt: null, pieces: [], cursor: 0, unitCount: 0, playing: null, textDone: false, stopped: false, done: false,
        timing: { id: generation, engineStart: engine, sendAt: sentAt, firstDeltaAt: null, firstSentenceAt: null, firstRequestAt: null, firstPlayingAt: null, endedAt: null, gapsMs: [], stops: [], fallbacks: [], pieces: [] } };
      speechTimings.push(reply.timing);
      emit();
    },
    /** The reply's text so far (all of it, not just the new part). Speaks each sentence that has become complete. */
    feed(text) {
      if (!reply || reply.stopped || reply.textDone) return;
      if (!reply.timing.firstDeltaAt && text) { reply.timing.firstDeltaAt = now(); mark("first-delta"); }
      take(text, false);
      schedule(); advance(); emit();
    },
    /** The reply has ended. With `complete` the unfinished tail is spoken too; without it (the reply failed) only whole sentences were. */
    finish(text, { complete = true } = {}) {
      if (!reply || reply.stopped || reply.textDone) return;
      take(text, complete);
      reply.textDone = true;
      schedule(); advance(); finishIfDone(); emit();
    },
    /** Stop everything now: pending requests are aborted, the audio is paused, the browser's voice is cancelled, nothing queued plays. `at` is when the
     *  owner pressed the key (an event's timeStamp), so the measured time includes the page's own delay. */
    stop({ reason = "stop", at = null, quiet = false } = {}) {
      const pressed = at === null ? now() : at;
      const mine = reply;
      if (mine) mine.stopped = true;
      if (mine) for (const piece of mine.pieces) drop(piece);
      let paused = true;
      try { paused = player.stop() !== false; } catch { /* nothing was playing */ }
      try { browser && browser.cancel(); } catch { /* nothing was speaking */ }
      const pausedAt = now();
      if (mine && !quiet) {
        mark("stop-pressed"); mark("audio-paused");
        mine.timing.stops.push({ via: reason, pressedAt: Math.round(pressed), pausedAt: Math.round(pausedAt), ms: Math.round((pausedAt - pressed) * 10) / 10, paused });
      }
      reply = null;
      emit();
      return mine ? mine.timing.stops[mine.timing.stops.length - 1] || null : null;
    },
    dispose() { this.stop({ quiet: true }); },
    get speaking() { return Boolean(reply && !reply.stopped && !reply.done && reply.pieces.length > 0); },
    get engine() { return reply ? (reply.switchAt !== null || reply.engine === "browser" ? "browser" : "groq") : ""; },
    get pieces() { return reply ? reply.pieces : []; },
    get session() { return session; },
  };
}
