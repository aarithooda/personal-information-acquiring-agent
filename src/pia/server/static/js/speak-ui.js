// The parts of spoken replies that need the page: the audio element, the browser's own voice, the hook that owns the queue, the "Speaking · Stop"
// control, the Settings preview and the ?voicedebug=1 timings. The queue itself is in speak.js, which Node tests with fakes.
import { html, useEffect, useRef, useState } from "../vendor/preact-htm.js";
import { api } from "./api.js";
import { toast } from "./ui.js";
import { createSpeaker, deriveTiming, newSession, speechTimings, summariseSpeech } from "./speak.js";
import { debugEnabled } from "./voice-ui.js";

const VOICE_PREF = "pia.browserVoice";      // which of this browser's voices reads (voices differ between devices, so this is kept on the device)
const CAP_DAY = "pia.speechCapDay";          // the day PIA's voice allowance ran out, so the rest of that day is read by the browser's voice
export const PREVIEW_TEXT = "This is how I will sound when I read a reply to you aloud.";

const session = newSession();                // lives as long as the page: a notice appears once however many discussions are opened

const remember = (key, value) => { try { if (value === null) localStorage.removeItem(key); else localStorage.setItem(key, value); } catch { /* private window: nothing is kept */ } };
const recall = (key) => { try { return localStorage.getItem(key); } catch { return null; } };

export const browserVoiceName = () => recall(VOICE_PREF) || "";
export const setBrowserVoiceName = (name) => remember(VOICE_PREF, name || null);

/** One audio element for the page: a piece is played by pointing it at an object URL. `stop()` pauses at once and answers whether it is paused. */
export function createAudioPlayer(makeAudio = () => new Audio()) {
  let audio = null;
  let current = null;
  const finish = (value) => { const waiting = current; current = null; if (waiting) waiting.resolve(value); };
  return {
    play(url, { onPlaying } = {}) {
      return new Promise((resolve, reject) => {
        if (!audio) audio = makeAudio();
        const mine = { resolve, reject };
        current = mine;
        audio.onplaying = () => { if (current === mine && onPlaying) onPlaying(); };
        audio.onended = () => { if (current === mine) { current = null; resolve({ ended: true }); } };
        audio.onerror = () => { if (current === mine) { current = null; reject(new Error("the audio could not be played")); } };
        audio.src = url;
        const started = audio.play();
        if (started && started.catch) started.catch((failure) => { if (current === mine && !(failure && failure.name === "AbortError")) { current = null; reject(failure); } });
      });
    },
    stop() {
      if (!audio) return true;
      audio.pause();
      finish({ stopped: true });
      return audio.paused;
    },
  };
}

/** The browser's own voice (speechSynthesis). An English voice that runs on this device is preferred, so nothing leaves the machine; the owner can pick another in Settings. */
export function createBrowserVoice({ synth = globalThis.speechSynthesis, Utterance = globalThis.SpeechSynthesisUtterance } = {}) {
  const list = () => { try { return synth ? synth.getVoices() : []; } catch { return []; } };
  const english = (voices) => voices.filter((voice) => /^en([-_]|$)/i.test(voice.lang || ""));
  const pick = () => {
    const voices = list();
    const chosen = browserVoiceName();
    const named = chosen && voices.find((voice) => voice.name === chosen);
    if (named) return named;
    const local = english(voices).filter((voice) => voice.localService);
    return local.find((voice) => /^en[-_]US/i.test(voice.lang)) || local[0] || null;
  };
  let loading = null;
  const voiceApi = {
    supported: Boolean(synth && Utterance),
    voices: () => list(),
    english: () => english(list()),
    pick,
    hasVoice: () => Boolean(pick()),
    /** Resolves once the browser has loaded its voices (Chrome fills the list a moment after the page starts), or after a short wait. */
    ready() {
      if (!synth || list().length > 0) return Promise.resolve();
      if (!loading) {
        loading = new Promise((resolve) => {
          const done = () => { synth.removeEventListener && synth.removeEventListener("voiceschanged", done); resolve(); };
          if (synth.addEventListener) synth.addEventListener("voiceschanged", done);
          setTimeout(done, 1500);
        });
      }
      return loading;
    },
    speak(text, { onStart } = {}) {
      return new Promise((resolve, reject) => {
        const utterance = new Utterance(text);
        const voice = pick();
        if (voice) { utterance.voice = voice; utterance.lang = voice.lang; }
        utterance.onstart = () => { if (onStart) onStart(); };
        utterance.onend = () => resolve();
        utterance.onerror = (event) => (event && (event.error === "canceled" || event.error === "interrupted") ? resolve() : reject(new Error((event && event.error) || "speech failed")));
        synth.speak(utterance);
      });
    },
    cancel() { try { if (synth) synth.cancel(); } catch { /* nothing was speaking */ } },
    speaking: () => Boolean(synth && synth.speaking),
  };
  return voiceApi;
}

const capStore = { get: () => recall(CAP_DAY), set: (day) => remember(CAP_DAY, day) };

/** Owns one speech queue for as long as the component lives. `state` is { speaking, engine } for the "Speaking · Stop" control. */
export function useSpeaker() {
  const [state, setState] = useState({ speaking: false, engine: "" });
  const box = useRef(null);
  if (box.current === null) {
    const browser = createBrowserVoice();
    browser.ready();
    box.current = { browser, speaker: createSpeaker({
      fetchSpeech: (text, { voice, signal }) => api.speak(text, voice, signal),
      player: createAudioPlayer(), browser, session, capStore, keepText: debugEnabled(),
      onState: setState, notify: ({ message }) => toast(message, { ms: 7000 }),
    }) };
    if (debugEnabled()) { window.__speechTimings = speechTimings; window.__speaker = box.current.speaker; window.__browserVoice = browser; }
  }
  useEffect(() => () => box.current.speaker.dispose(), []);
  return { state, speaker: box.current.speaker, browser: box.current.browser };
}

/** "Speaking · Stop" beside the status line. */
export function SpeakingControl({ state, onStop }) {
  if (!state.speaking) return null;
  return html`<span class="speaking"><span aria-hidden="true" class="dot"></span>Speaking${state.engine === "browser" ? " (browser voice)" : ""} ·
    <button class="textlink" type="button" onClick=${(event) => onStop(event)}>Stop</button></span>`;
}

// ---- Settings: hear a voice ----
let preview = null;   // the preview in progress: { stop() }

/** Plays the sample in `voice` ("browser" for the browser's own). Resolves { ok, message }. Groq's voices go through the same server endpoint as replies, so
 *  they get the same refusals (terms, switched off, allowance, failure) and say so in plain words. Calling it again, or `stopPreview()`, stops the sample. */
export async function playPreview(voice) {
  stopPreview();
  const browser = createBrowserVoice();
  const controller = new AbortController();
  const player = createAudioPlayer();
  const mine = { stop() { controller.abort(); player.stop(); browser.cancel(); } };
  preview = mine;
  try {
    if (voice === "browser") {
      await browser.ready();
      if (!browser.hasVoice()) return { ok: false, message: "This browser has no English voice on this device." };
      await browser.speak(PREVIEW_TEXT);
      return { ok: true, message: "" };
    }
    const blob = await api.speak(PREVIEW_TEXT, voice, controller.signal);
    const url = URL.createObjectURL(blob);
    try { await player.play(url); } finally { URL.revokeObjectURL(url); }
    return { ok: true, message: "" };
  } catch (failure) {
    if (failure && failure.name === "AbortError") return { ok: true, message: "" };
    return { ok: false, message: (failure && failure.message) || "The voice could not be played." };
  } finally {
    if (preview === mine) preview = null;
  }
}

export function stopPreview() { if (preview) { preview.stop(); preview = null; } }

// ---- ?voicedebug=1: the 9.1 speech timings ----
export function SpeechDebug() {
  const [, tick] = useState(0);
  useEffect(() => { const timer = setInterval(() => tick((n) => n + 1), 1000); return () => clearInterval(timer); }, []);
  const summary = summariseSpeech(speechTimings);
  const last = speechTimings.length ? deriveTiming(speechTimings[speechTimings.length - 1]) : null;
  const ms = (value) => (value === null || value === undefined ? "–" : `${value} ms`);
  const copy = () => {
    const text = JSON.stringify({ at: new Date().toISOString(), summary, replies: speechTimings.map(deriveTiming) }, null, 2);
    navigator.clipboard.writeText(text).then(() => toast("Speech timings copied"), () => toast("Could not copy. Select the table instead.", { error: true }));
  };
  return html`<aside class="voice-debug speech-debug" aria-label="Speech timings (debug)">
    <h2>Speech timings <span>debug</span></h2>
    <p>${summary.replies} replies · send to voice p50 ${ms(summary.replyToVoiceMs.p50)} p90 ${ms(summary.replyToVoiceMs.p90)} · first sentence to audio p50 ${ms(summary.firstSentenceToAudioMs.p50)} p90 ${ms(summary.firstSentenceToAudioMs.p90)}</p>
    <p>gaps p50 ${ms(summary.gapMs.p50)} p90 ${ms(summary.gapMs.p90)} max ${ms(summary.gapMs.max)} · stop p50 ${ms(summary.stopMs.p50)} max ${ms(summary.stopMs.max)}</p>
    ${last && html`<p>last: ${last.engineStart}${last.fallbacks.length ? ` → fell back (${last.fallbacks.map((f) => f.kind).join(", ")})` : ""} · ${last.pieces.length} pieces · to voice ${ms(last.replyToVoiceMs)}</p>`}
    <button class="btn small" type="button" onClick=${copy}>Copy JSON</button>
  </aside>`;
}
