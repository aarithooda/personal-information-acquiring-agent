// Voice input for a discussion: the pure logic (no DOM, no Preact, so Node can test it) and the recorder that drives it.
//
// Tap the mic to record, tap again to stop. The recording goes to the server as one request and comes back as text, which lands in the
// composer to be checked (the default) or is sent straight away (the opt-in setting). Audio is held in memory only; nothing here stores it.
//
// States: idle -> recording -> transcribing -> review -> (sent | cleared) -> idle. Cancelling, a recording that is too short and a transcript
// with nothing in it all go back to where the owner was (idle, or review when a transcript is still in the composer).

export const LIMIT_SECONDS = 120;        // a recording stops by itself here
export const MIN_SECONDS = 1;            // shorter than this is an accidental tap: discarded without being sent anywhere
export const REPLACE_QUESTION = "Replace what is in the box with a new recording?";
export const REVIEW_NOTE = "Check what PIA heard, then send";
export const READY_ANNOUNCEMENT = "Transcript ready to review";

export const HINTS = {
  tooShort: "That was too short to hear. Tap the mic, speak, then tap it again.",
  empty: "PIA did not catch any words. Try again a little closer to the microphone.",
  cancelled: "Recording cancelled. Nothing was sent.",
  limit: "That reached the two-minute limit, so PIA stopped listening. Transcribing what was recorded.",
  limitDone: "That reached the two-minute limit. Check the text, and record again for the rest.",
  disconnected: "The microphone was disconnected, so the recording stopped. Tap the mic to try again.",
  disconnectedPart: "The microphone was disconnected part-way. Transcribing what was heard before that.",
  disconnectedDone: "The microphone was disconnected part-way. Check the text, and record again if it is cut short.",
  unsupported: "This browser cannot record audio on this page. Voice input needs a current Chrome or Edge, and a secure page (localhost or https). You can keep typing.",
  denied: "PIA cannot use the microphone. Allow it for this site in the browser's address bar or settings, then tap the mic again. You can keep typing.",
  missing: "No microphone was found. Plug one in, then tap the mic again. You can keep typing.",
  busy: "The microphone is being used by another app. Close it there, then tap the mic again.",
  failed: "The recording could not be turned into text. Tap the mic to try again, or type instead.",
};

// ---------- pure helpers ----------

/** The first of `types` that the browser's MediaRecorder says it can write (`isTypeSupported(type)`), or "" to let it choose. */
export const MIME_PREFERENCE = ["audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus", "audio/mp4"];
export function pickMimeType(isTypeSupported, types = MIME_PREFERENCE) {
  if (typeof isTypeSupported !== "function") return "";
  for (const type of types) {
    try { if (isTypeSupported(type)) return type; } catch { /* a browser that throws for a type does not support it */ }
  }
  return "";
}

/** The plain-words message for a getUserMedia / MediaRecorder failure. */
export function micErrorMessage(error) {
  const name = error && error.name;
  if (name === "NotAllowedError" || name === "SecurityError" || name === "PermissionDeniedError") return HINTS.denied;
  if (name === "NotFoundError" || name === "OverconstrainedError" || name === "DevicesNotFoundError") return HINTS.missing;
  if (name === "NotReadableError" || name === "TrackStartError" || name === "AbortError") return HINTS.busy;
  return HINTS.failed;
}

export function formatClock(seconds) {
  const whole = Math.max(0, Math.floor(seconds));
  return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, "0")}`;
}

/** Nearest-rank percentile (p in 0..100) of a list of numbers; null for an empty list. */
export function percentile(values, p) {
  const sorted = values.filter((v) => Number.isFinite(v)).sort((a, b) => a - b);
  if (sorted.length === 0) return null;
  return sorted[Math.max(0, Math.min(sorted.length - 1, Math.ceil((p / 100) * sorted.length) - 1))];
}

const words = (text) => String(text || "").toLowerCase().match(/[\p{L}\p{N}']+/gu) || [];

/**
 * Whether what is in the composer is still the transcript, edited, rather than something typed over all of it. It is when the composer is not
 * blank and still holds at least 30% of the transcript's words (at least one). Fixing a mis-heard word keeps the message a spoken one; selecting
 * everything and typing a new question does not.
 */
export function retainsTranscript(draft, transcript) {
  const mine = words(draft);
  const heard = words(transcript);
  if (mine.length === 0 || heard.length === 0) return false;
  const available = new Map();
  for (const word of heard) available.set(word, (available.get(word) || 0) + 1);
  let shared = 0;
  for (const word of mine) {
    if (available.get(word) > 0) { available.set(word, available.get(word) - 1); shared += 1; }
  }
  return shared >= Math.max(1, Math.ceil(heard.length * 0.3));
}

/** Whether a transcript is worth putting in front of the owner: it has words, and the audio was not under a second long. */
export function usableTranscript(text, seconds) {
  if (!String(text || "").trim()) return false;
  return !(Number.isFinite(seconds) && seconds > 0 && seconds < MIN_SECONDS);
}

// ---------- the state machine ----------

export const initialVoice = () => ({ phase: "idle", transcript: "", hint: "" });

const resting = (state) => (state.transcript ? "review" : "idle");  // where a cancelled or failed step returns to

/** One step of the voice state machine. Pure: returns a new state; an event that makes no sense in the current phase changes nothing. */
export function voiceReduce(state, event) {
  switch (event.type) {
    case "start":
      return state.phase === "idle" || state.phase === "review" ? { ...state, phase: "recording", hint: "" } : state;
    case "stop":  // the owner tapped again (or the limit was reached): too short is dropped here, nothing is uploaded
      if (state.phase !== "recording") return state;
      if (event.seconds < MIN_SECONDS) return { ...state, phase: resting(state), hint: HINTS.tooShort };
      return { ...state, phase: "transcribing", hint: event.hint || "" };
    case "cancel":
      return state.phase === "recording" || state.phase === "transcribing" ? { ...state, phase: resting(state), hint: HINTS.cancelled } : state;
    case "transcript": {
      if (state.phase !== "transcribing") return state;
      const text = String(event.text || "").trim();
      if (!usableTranscript(text, event.seconds)) return { ...state, phase: resting(state), hint: HINTS.empty };
      return { phase: "review", transcript: text, hint: event.hint || "" };
    }
    case "failed":
      return state.phase === "recording" || state.phase === "transcribing" ? { ...state, phase: resting(state), hint: event.message || HINTS.failed } : state;
    case "error":  // the microphone could not be opened
      return { ...state, phase: resting(state), hint: event.message || HINTS.failed };
    case "edit":  // the composer changed: clearing it or typing over all of it makes the message a typed one again
      if (state.phase !== "review") return state;
      return retainsTranscript(event.draft, state.transcript) ? state : { phase: "idle", transcript: "", hint: "" };
    case "clear":
    case "sent":
      return { phase: "idle", transcript: "", hint: "" };
    case "restore":  // a send was refused (busy, offline): the text is back in the composer and is still the spoken message
      return event.transcript ? { phase: "review", transcript: event.transcript, hint: "" } : state;
    case "dismiss":
      return state.hint ? { ...state, hint: "" } : state;
    default:
      return state;
  }
}

/** `input_mode` for the message being sent from the composer. */
export function inputModeFor(state, draft) {
  return state.phase === "review" && state.transcript && retainsTranscript(draft, state.transcript) ? "voice" : "text";
}

/** Starting a recording would replace what is in the composer: true when that is anything other than an untouched transcript. */
export function needsReplaceConfirm(state, draft) {
  if (!String(draft || "").trim()) return false;
  return !(state.phase === "review" && draft === state.transcript);
}

// ---------- timings (SPEC 9.1 instrumentation) ----------

export const timings = [];   // one entry per recording that reached the server, newest last
const MARK_PREFIX = "voice:";

/** A performance.mark named voice:<name>; harmless where performance.mark is missing. */
export function voiceMark(name, env = globalThis) {
  try { env.performance.mark(MARK_PREFIX + name); } catch { /* no performance API: instrumentation is optional */ }
}

export function summariseTimings(entries) {
  const stop = entries.map((e) => e.stopToTranscriptMs);
  const upload = entries.map((e) => e.uploadMs);
  const reply = entries.map((e) => e.sendToFirstDeltaMs);
  const round = (v) => (v === null ? null : Math.round(v));
  return {
    transcriptions: entries.length,
    stopToTranscriptMs: { p50: round(percentile(stop, 50)), p90: round(percentile(stop, 90)), max: round(percentile(stop, 100)) },
    uploadToTranscriptMs: { p50: round(percentile(upload, 50)), p90: round(percentile(upload, 90)) },
    sendToFirstDeltaMs: { p50: round(percentile(reply, 50)), p90: round(percentile(reply, 90)) },
  };
}

// ---------- the recorder ----------

/** The browser pieces the recorder needs, read at call time so a test can supply fakes. */
export function browserEnv() {
  return {
    get mediaDevices() { return globalThis.navigator && globalThis.navigator.mediaDevices; },
    get MediaRecorder() { return globalThis.MediaRecorder; },
    get AudioContext() { return globalThis.AudioContext || globalThis.webkitAudioContext; },
    get secure() { return globalThis.isSecureContext !== false; },
    now: () => globalThis.performance.now(),
    setTimeout: (fn, ms) => globalThis.setTimeout(fn, ms),
    clearTimeout: (id) => globalThis.clearTimeout(id),
    mark: (name) => voiceMark(name),
  };
}

export function voiceSupported(env = browserEnv()) {
  return Boolean(env.secure && env.mediaDevices && typeof env.mediaDevices.getUserMedia === "function" && env.MediaRecorder);
}

/**
 * The recorder. `transcribe(blob, signal)` uploads a recording and resolves {text, seconds}; `onChange(state)` is told of every state change;
 * `onTranscript(text)` of every usable transcript (the owner's review-or-send choice is made by the caller). Nothing is kept after a recording
 * has been uploaded or discarded: the chunks are dropped and the microphone is released.
 */
export function createVoice({ env = browserEnv(), transcribe, onChange = () => {}, onTranscript = () => {}, limitSeconds = LIMIT_SECONDS }) {
  let state = initialVoice();
  let session = null;      // the recording in progress: { stream, recorder, chunks, startedAt, limitTimer, mime, context, analyser, ended, aborted, disconnected }
  let upload = null;       // the upload in progress: { controller }
  let starting = false;
  let disposed = false;
  let generation = 0;      // bumps on every start/cancel so a late callback from an old recording is ignored

  const dispatch = (event) => {
    const next = voiceReduce(state, event);
    if (next !== state) { state = next; if (!disposed) onChange(state); }
    return state;
  };

  const release = (current) => {  // let go of the microphone (the browser's recording indicator goes off) and the audio graph
    if (!current) return;
    env.clearTimeout(current.limitTimer);
    try { for (const track of current.stream.getTracks()) track.stop(); } catch { /* already stopped */ }
    try { if (current.context && current.context.state !== "closed") current.context.close(); } catch { /* ignore */ }
  };

  const elapsed = () => (session ? (env.now() - session.startedAt) / 1000 : 0);

  const finishRecording = (current, id) => {  // the recorder has stopped and has delivered its last data
    if (!current.stopping && !current.aborted && session === current && state.phase === "recording") {  // it stopped by itself (the device went away)
      current.seconds = Math.min(elapsed(), limitSeconds);
      current.disconnected = true;
      current.after = HINTS.disconnectedDone;
      dispatch({ type: "stop", seconds: current.seconds, hint: HINTS.disconnectedPart });
    }
    release(current);
    if (session === current) session = null;
    if (current.aborted || id !== generation || disposed) return;
    const seconds = current.seconds;
    if (seconds < MIN_SECONDS || current.chunks.length === 0) { dispatch({ type: "stop", seconds: 0 }); if (current.disconnected) dispatch({ type: "error", message: HINTS.disconnected }); return; }
    const blob = new Blob(current.chunks, { type: current.mime || (current.chunks[0] && current.chunks[0].type) || "audio/webm" });
    current.chunks = [];
    sendRecording(blob, seconds, current.after, id);
  };

  const sendRecording = (blob, seconds, hint, id) => {
    const controller = new AbortController();
    upload = { controller };
    const stopAt = env.now();
    env.mark("record-stop");
    env.mark("upload-start");
    const uploadAt = env.now();
    Promise.resolve().then(() => transcribe(blob, controller.signal)).then((result) => {
      if (id !== generation || disposed) return;
      upload = null;
      env.mark("transcript");
      const doneAt = env.now();
      const text = result && typeof result.text === "string" ? result.text : "";
      const accepted = usableTranscript(text, result && result.seconds);
      dispatch({ type: "transcript", text, seconds: result && result.seconds, hint });
      if (accepted) {
        timings.push({ at: Date.now(), audioSeconds: Math.round(seconds * 10) / 10, stopToTranscriptMs: Math.round(doneAt - stopAt), uploadMs: Math.round(doneAt - uploadAt), sendToFirstDeltaMs: null, bytes: blob.size, chars: text.length });
        onTranscript(state.transcript);
      }
    }, (failure) => {
      if (id !== generation || disposed) return;
      upload = null;
      if (failure && failure.name === "AbortError") return;
      dispatch({ type: "failed", message: failure && failure.message ? failure.message : HINTS.failed });
    });
  };

  const beginStop = (during = "", after = "") => {  // stop writing: the last data arrives through the recorder's own stop event
    if (!session || state.phase !== "recording") return;
    const current = session;
    current.seconds = Math.min(elapsed(), limitSeconds);
    current.stopping = true;
    current.after = after;
    dispatch({ type: "stop", seconds: current.seconds, hint: during });
    env.clearTimeout(current.limitTimer);
    try { if (current.recorder.state !== "inactive") current.recorder.stop(); else finishRecording(current, generation); } catch { finishRecording(current, generation); }
  };

  const start = async () => {
    if (starting || state.phase === "recording" || state.phase === "transcribing" || disposed) return false;
    if (!voiceSupported(env)) { dispatch({ type: "error", message: HINTS.unsupported }); return false; }
    starting = true;
    const id = (generation += 1);
    let stream;
    try {
      stream = await env.mediaDevices.getUserMedia({ audio: true });
    } catch (failure) {
      starting = false;
      if (id === generation) dispatch({ type: "error", message: micErrorMessage(failure) });
      return false;
    }
    starting = false;
    if (id !== generation || disposed) { try { for (const track of stream.getTracks()) track.stop(); } catch { /* ignore */ } return false; }
    const mime = pickMimeType((type) => env.MediaRecorder.isTypeSupported(type));
    let recorder;
    try {
      recorder = mime ? new env.MediaRecorder(stream, { mimeType: mime }) : new env.MediaRecorder(stream);
    } catch (failure) {
      for (const track of stream.getTracks()) track.stop();
      dispatch({ type: "error", message: micErrorMessage(failure) });
      return false;
    }
    const current = { stream, recorder, chunks: [], startedAt: env.now(), limitTimer: null, mime: recorder.mimeType || mime, context: null, analyser: null, seconds: 0, after: "", stopping: false, aborted: false, disconnected: false };
    session = current;
    try {  // the waveform: an analyser on the same stream; recording does not depend on it
      const Context = env.AudioContext;
      if (Context) {
        current.context = new Context();
        current.analyser = current.context.createAnalyser();
        current.analyser.fftSize = 512;
        current.context.createMediaStreamSource(stream).connect(current.analyser);
      }
    } catch { current.analyser = null; }
    recorder.ondataavailable = (event) => { if (event.data && event.data.size > 0) current.chunks.push(event.data); };
    recorder.onstop = () => finishRecording(current, id);
    recorder.onerror = () => { current.disconnected = true; beginStop(HINTS.disconnectedPart, HINTS.disconnectedDone); };
    for (const track of stream.getAudioTracks ? stream.getAudioTracks() : []) {
      track.onended = () => { if (session === current && state.phase === "recording") { current.disconnected = true; beginStop(HINTS.disconnectedPart, HINTS.disconnectedDone); } };
    }
    current.limitTimer = env.setTimeout(() => beginStop(HINTS.limit, HINTS.limitDone), limitSeconds * 1000);
    recorder.start(250);
    dispatch({ type: "start" });
    return true;
  };

  const stop = () => beginStop();

  const cancel = () => {
    if (state.phase === "recording" && session) {
      const current = session;
      current.aborted = true;
      generation += 1;
      try { if (current.recorder.state !== "inactive") current.recorder.stop(); } catch { /* ignore */ }
      release(current);
      session = null;
      dispatch({ type: "cancel" });
    } else if (state.phase === "transcribing") {
      generation += 1;
      if (upload) upload.controller.abort();
      upload = null;
      dispatch({ type: "cancel" });
    } else if (starting) {
      generation += 1;  // the permission prompt is still open: whatever it grants is released on arrival
      starting = false;
    }
  };

  return {
    start, stop, cancel,
    edit: (draft) => dispatch({ type: "edit", draft }),
    clear: () => dispatch({ type: "clear" }),
    sent: () => dispatch({ type: "sent" }),
    restore: (transcript) => dispatch({ type: "restore", transcript }),
    dismiss: () => dispatch({ type: "dismiss" }),
    get state() { return state; },
    get analyser() { return session ? session.analyser : null; },
    get startedAt() { return session ? session.startedAt : null; },
    elapsed,
    dispose() { disposed = true; generation += 1; if (session) { session.aborted = true; try { session.recorder.stop(); } catch { /* ignore */ } release(session); session = null; } if (upload) upload.controller.abort(); },
  };
}
