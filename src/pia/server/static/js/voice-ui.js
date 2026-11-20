// The parts of voice input that need the page: the hook that owns the recorder, the mic button, the recording bar (waveform and timer),
// and the ?voicedebug=1 overlay. The logic itself is in voice.js, which Node tests without a browser.
import { html, useEffect, useRef, useState } from "../vendor/preact-htm.js";
import { Icon, toast } from "./ui.js";
import { LIMIT_SECONDS, REVIEW_NOTE, createVoice, formatClock, initialVoice, summariseTimings, timings } from "./voice.js";

export const debugEnabled = () => {
  try { return new URLSearchParams(location.search).get("voicedebug") === "1"; } catch { return false; }
};

/** Owns one recorder for as long as the component lives. `transcribe(blob, signal)` uploads; `onTranscript(text)` receives each usable transcript. */
export function useVoice({ transcribe, onTranscript }) {
  const [state, setState] = useState(initialVoice);
  const latest = useRef({ transcribe, onTranscript });
  latest.current = { transcribe, onTranscript };
  const box = useRef(null);
  if (box.current === null) {
    box.current = createVoice({
      transcribe: (blob, signal) => latest.current.transcribe(blob, signal),
      onChange: setState,
      onTranscript: (text) => latest.current.onTranscript(text),
    });
    if (debugEnabled()) window.__voiceTimings = timings;
  }
  useEffect(() => () => box.current.dispose(), []);
  return { state, voice: box.current };
}

/** The mic button. Its name says what a tap will do; `aria-pressed` is true while recording. */
export function MicButton({ phase, autoSend, disabled, onClick, innerRef }) {
  const recording = phase === "recording";
  const transcribing = phase === "transcribing";
  const label = recording ? (autoSend ? "Stop and send" : "Stop recording") : transcribing ? "Transcribing" : "Start recording";
  return html`<button type="button" ref=${innerRef} class=${"mic-btn" + (recording ? " on" : "")} aria-pressed=${recording ? "true" : "false"} aria-label=${label} title=${label}
    aria-busy=${transcribing ? "true" : undefined} disabled=${disabled || transcribing} onClick=${onClick}><${Icon} name="mic" size=${19} /></button>`;
}

function Waveform({ voice }) {
  const canvas = useRef(null);
  useEffect(() => {
    const element = canvas.current;
    if (!element) return undefined;
    const reduced = matchMedia("(prefers-reduced-motion: reduce)").matches;
    const context = element.getContext("2d");
    const style = getComputedStyle(element);
    let frame = 0;
    let last = 0;
    let samples = null;
    const draw = (stamp) => {
      frame = requestAnimationFrame(draw);
      if (stamp - last < (reduced ? 120 : 33)) return;
      last = stamp;
      const analyser = voice.analyser;
      const ratio = devicePixelRatio || 1;
      const width = Math.round(element.clientWidth * ratio);
      const height = Math.round(element.clientHeight * ratio);
      if (element.width !== width || element.height !== height) { element.width = width; element.height = height; }
      context.clearRect(0, 0, width, height);
      context.fillStyle = style.color;
      const bars = Math.max(8, Math.floor(width / (4 * ratio)));
      if (analyser) {
        if (!samples || samples.length !== analyser.fftSize) samples = new Uint8Array(analyser.fftSize);
        analyser.getByteTimeDomainData(samples);
      }
      const step = samples ? Math.floor(samples.length / bars) : 0;
      for (let index = 0; index < bars; index += 1) {
        let peak = 0;
        if (samples) for (let at = index * step; at < (index + 1) * step; at += 1) peak = Math.max(peak, Math.abs(samples[at] - 128) / 128);
        const bar = Math.max(2 * ratio, Math.min(1, peak * 2.4) * height);
        context.fillRect(index * 4 * ratio, (height - bar) / 2, 2.4 * ratio, bar);
      }
    };
    frame = requestAnimationFrame(draw);
    return () => cancelAnimationFrame(frame);
  }, [voice]);
  return html`<canvas ref=${canvas} class="rec-wave" aria-hidden="true"></canvas>`;
}

/** What replaces the text box while recording or transcribing. */
export function RecordingBar({ phase, voice }) {
  const [seconds, setSeconds] = useState(0);
  useEffect(() => {
    if (phase !== "recording") return undefined;
    setSeconds(0);
    const timer = setInterval(() => setSeconds(voice.elapsed()), 250);
    return () => clearInterval(timer);
  }, [phase, voice]);
  if (phase === "transcribing") return html`<div class="recbar" role="status"><span class="rec-text">Transcribing…</span><span class="rec-hint">Esc to cancel</span></div>`;
  const near = seconds >= LIMIT_SECONDS - 15;
  return html`<div class="recbar recording">
    <${Waveform} voice=${voice} />
    <span class=${"rec-time" + (near ? " near" : "")}>${formatClock(seconds)}<span class="rec-of"> / ${formatClock(LIMIT_SECONDS)}</span></span>
    <span class="rec-hint">Tap to stop · Esc to cancel</span>
  </div>`;
}

export function ReviewNote() {
  return html`<p class="voice-note"><${Icon} name="mic" size=${14} /><span>${REVIEW_NOTE}</span></p>`;
}

/** ?voicedebug=1 only: the timings behind SPEC 9.1, with a button that copies them as JSON. */
export function VoiceDebug() {
  const [, tick] = useState(0);
  useEffect(() => { const timer = setInterval(() => tick((n) => n + 1), 1000); return () => clearInterval(timer); }, []);
  const summary = summariseTimings(timings);
  const copy = () => {
    const text = JSON.stringify({ at: new Date().toISOString(), summary, timings }, null, 2);
    navigator.clipboard.writeText(text).then(() => toast("Voice timings copied"), () => toast("Could not copy. Select the table instead.", { error: true }));
  };
  const ms = (value) => (value === null || value === undefined ? "–" : `${value} ms`);
  return html`<aside class="voice-debug" aria-label="Voice timings (debug)">
    <h2>Voice timings <span>debug</span></h2>
    <p>${summary.transcriptions} recordings · stop to transcript p50 ${ms(summary.stopToTranscriptMs.p50)}, p90 ${ms(summary.stopToTranscriptMs.p90)}</p>
    <ol>${timings.slice(-8).map((entry) => html`<li>${entry.audioSeconds} s of audio · ${ms(entry.stopToTranscriptMs)}${entry.sendToFirstDeltaMs ? ` · first words ${ms(entry.sendToFirstDeltaMs)}` : ""}</li>`)}</ol>
    <button class="btn small" type="button" onClick=${copy}>Copy JSON</button>
  </aside>`;
}
