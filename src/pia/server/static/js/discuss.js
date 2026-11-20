// A discussion: the conversation, its composer and the margin that remembers where it started.
// What the owner typed is rendered as plain text. A reply goes through markup.js, which builds elements itself and never
// inserts model text as HTML (the one exception, a typeset formula, is inside markup.js).
import { html, useCallback, useEffect, useMemo, useRef, useState } from "../vendor/preact-htm.js";
import { api } from "./api.js";
import { useDeleteDiscussion } from "./delete-dialog.js";
import { Chip, Empty, ErrorNote, Icon, InlineConfirm, Menu, Skeleton, Toggle, go, itemHref, toast, useLoad } from "./ui.js";
import { SpeakingControl, SpeechDebug, useSpeaker } from "./speak-ui.js";
import { MicButton, RecordingBar, ReviewNote, VoiceDebug, debugEnabled, useVoice } from "./voice-ui.js";
import { READY_ANNOUNCEMENT, REPLACE_QUESTION, inputModeFor, needsReplaceConfirm, timings, voiceMark } from "./voice.js";
import { mergeSources, searchLines, searchSummary, sourceByline, sourceKindLabel, verificationNote } from "./sources.js";
import { Markup } from "./markup.js";
import { RecordSection, focusRecord } from "./record-ui.js";
import { canMakeRecord, recordActionLabel } from "./record-logic.js";
import { KIND_LABELS, dateTime, plural, startedFrom } from "./util.js";

const COMPOSER_MAX_LINES = 8;
const FOLLOW_PX = 240;  // follow a streaming reply down the page unless the owner has scrolled up this far

// An owner's message: plain paragraphs, never interpreted (what they typed is what is shown; single line breaks are kept).
function Plain({ text }) {
  return text.split(/\n{2,}/).filter((part) => part.trim()).map((part) => html`<p>${part}</p>`);
}

// A source's row in the margin, found by its number: opens the collapsed phone list, scrolls to it, marks it for a moment.
function showSource(number) {
  const list = document.getElementById("sources");
  if (list && !list.open) list.open = true;
  requestAnimationFrame(() => {
    const row = document.getElementById("source-" + number);
    if (!row) return;
    row.scrollIntoView({ block: "nearest", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
    row.classList.add("flash");
    row.focus({ preventScroll: true });
    setTimeout(() => row.classList.remove("flash"), 2200);
  });
}

// "▸ Searched arXiv and OpenAlex · 6 results": what was looked at for this reply, and what each source said.
function SearchLine({ searched }) {
  const [open, setOpen] = useState(false);
  if (!Array.isArray(searched) || searched.length === 0) return null;
  const lines = searchLines(searched);
  return html`<div class="searched">
    <button class="textlink" type="button" aria-expanded=${open} onClick=${() => setOpen(!open)}>${open ? "▾" : "▸"} ${searchSummary(searched)}</button>
    ${open && html`<ul class="search-detail">${lines.map((line) => html`<li key=${line.key} class=${line.failed ? "failed" : ""}>
      <span class="adapter">${line.adapter}</span> ${line.query && html`<span class="q">${line.query}</span>`} <span class="result">${line.result}</span></li>`)}</ul>`}
  </div>`;
}

function Message({ message, last, busy, onRetry, known, titles, target }) {
  const mine = message.role === "owner";
  return html`<article class=${"msg " + (mine ? "owner" : "assistant") + (target ? " target" : "")} data-id=${message.id} aria-label=${target ? (mine ? "Your message, the evidence being shown" : "PIA's message, the evidence being shown") : undefined}>
    <h3 class="who">${mine ? "You" : "PIA"}${mine && message.input_mode === "voice" && html`<span class="mic" title="Spoken"><${Icon} name="mic" size=${13} /><span class="sr">Spoken</span></span>`}</h3>
    <div class="body">${mine ? html`<${Plain} text=${message.content} />` : html`<${Markup} text=${message.content} known=${known} titles=${titles} verification=${message.verification} onCite=${showSource} />`}</div>
    ${!mine && verificationNote(message) && html`<p class="checknote">${verificationNote(message)}</p>`}
    ${!mine && html`<${SearchLine} searched=${message.searched} />`}
    ${message.status === "interrupted" && html`<p class="stopped">Stopped</p>`}
    ${message.status === "failed" && html`<div class="fail"><${ErrorNote} message=${message.error || "This reply could not be finished."}
      retry=${last && !busy ? onRetry : undefined} /></div>`}
  </article>`;
}

function Streaming({ text, known, titles }) {
  return html`<article class="msg assistant live" aria-label="PIA is writing">
    <h3 class="who">PIA</h3>
    <div class="body"><${Markup} text=${text} known=${known} titles=${titles} onCite=${showSource} /></div>
  </article>`;
}

// One source in the margin: its number, what kind it is, its title and byline, and a way to open it. Opening is recorded
// (POST .../open) without waiting for it, so the new tab is never delayed. A library item opens in PIA's reader.
function SourceRow({ source, route, onOpen }) {
  const inLibrary = source.item_id !== null && source.item_id !== undefined;
  const byline = sourceByline(source);
  const label = `${inLibrary ? "Read in PIA" : "Open in a new tab"}: ${source.title}`;
  return html`<li class=${"source" + (source.opened ? " opened" : "")} id=${"source-" + source.ordinal} tabindex="-1">
    <span class="ord" aria-hidden="true">${source.ordinal}</span>
    <div class="sbody">
      <span class="kind">${sourceKindLabel(source)}</span>
      <span class="stitle">${source.title}</span>
      ${byline && html`<span class="by">${byline}</span>`}
    </div>
    ${inLibrary
      ? html`<a class="open" href=${itemHref(route, source.item_id)} aria-label=${label} title="Read in PIA" onClick=${() => onOpen(source)}><${Icon} name="article" size=${15} /></a>`
      : html`<a class="open" href=${source.url} target="_blank" rel="noopener noreferrer" aria-label=${label} title="Open in a new tab" onClick=${() => onOpen(source)}><${Icon} name="external" size=${15} /></a>`}
  </li>`;
}

function Margin({ discussion, route, sources, onOpen, spoken, record }) {
  const anchor = discussion.anchor || {};
  return html`<aside class="margin" aria-label="Where this started">
    <div class="margin-block">
      <h2>Started from</h2>
      <p class="from"><${Icon} name=${anchor.kind || "article"} size=${15} /><span>${anchor.title}</span></p>
      <p class="meta">${[KIND_LABELS[anchor.kind], anchor.source].filter(Boolean).join("  ·  ")}</p>
      ${discussion.item_id !== null && anchor.item_available !== false
        ? html`<a class="textlink" href=${itemHref(route, discussion.item_id)}>Read it again</a>`
        : html`<p class="meta">The original item is no longer in PIA.</p>`}
    </div>
    ${sources.length > 0 && html`<details class="margin-block sources" id="sources" open=${!matchMedia("(max-width: 899px)").matches}>
      <summary><h2>Sources <span class="count">${sources.length}</span></h2></summary>
      <ol class="source-list">${sources.map((source) => html`<${SourceRow} key=${source.id} source=${source} route=${route} onOpen=${onOpen} />`)}</ol>
    </details>`}
    ${record && html`<div class="margin-block record-action">
      <button class="btn small" id="make-record" type="button" disabled=${record.disabled} aria-busy=${record.writing ? "true" : undefined} onClick=${record.onClick}>${record.label}</button>
      ${record.hint && html`<p class="meta">${record.hint}</p>`}
    </div>`}
    ${spoken && html`<div class="margin-block spoken">
      <${Toggle} checked=${spoken.on} onChange=${spoken.set} label="Spoken replies" />
      <p class="meta">${spoken.on ? "Each sentence is read aloud as it is written. Esc stops it." : "Replies are not read aloud."}</p>
    </div>`}
  </aside>`;
}

function Conversation({ discussion, boot, route }) {
  const [messages, setMessages] = useState(discussion.messages);
  const [title, setTitle] = useState(discussion.title);
  const [status, setStatus] = useState(discussion.status);
  const [phase, setPhase] = useState("idle");        // idle | waiting (no words yet) | streaming
  const [live, setLive] = useState("");
  const [line, setLine] = useState("");              // the italic status line under the composer
  const [announce, setAnnounce] = useState("");      // what a screen reader hears: each finished paragraph, not each word
  const [problem, setProblem] = useState(null);      // { message, retryable }
  const [sources, setSources] = useState(discussion.sources || []);
  const [draft, setDraft] = useState("");
  const [record, setRecord] = useState(discussion.record || null);   // the learning record (only ever made on request)
  const [writingRecord, setWritingRecord] = useState(false);
  const [recordProblem, setRecordProblem] = useState(null);
  const [settings, setSettings] = useState({ speak_default: false, voice: "hannah" });   // Settings > Discussions: spoken replies by default, the voice
  const [speakFlag, setSpeakFlag] = useState(discussion.speak === undefined ? null : discussion.speak);   // this discussion's own choice; null follows Settings
  const [autoSend, setAutoSend] = useState(false);       // Settings > Discussions: send what I say without reviewing (off unless the owner turned it on)
  const [askReplace, setAskReplace] = useState(false);   // starting a recording would replace text in the composer
  const [renaming, setRenaming] = useState(false);
  const [rename, setRename] = useState("");
  const del = useDeleteDiscussion(() => go(["library"], { tab: "discussions" }));
  const stop = useRef(null);                         // aborts the stream in flight
  const frame = useRef(0);
  const field = useRef(null);
  const announced = useRef(0);
  const counter = useRef(0);
  const mic = useRef(null);
  const placed = useRef(false);                      // a transcript was just put in the composer: focus it once it is showing
  const sentAt = useRef(0);                          // when a spoken message was sent, for the first-words timing
  const enabled = boot.discussions && boot.discussions.enabled;
  const busy = phase !== "idle";
  const wasBusy = useRef(false);
  useEffect(() => {  // the Stop button held the keyboard focus and is gone when the reply ends: put the focus back in the box, not on the page
    if (wasBusy.current && !busy && (!document.activeElement || document.activeElement === document.body)) field.current?.focus();
    wasBusy.current = busy;
  }, [busy]);
  const archived = status === "archived";
  const last = messages[messages.length - 1];

  // A link from Interests > Learning (#/discuss/:id?m=:message) lands on the exact message: scrolled into view, briefly highlighted, focusable.
  const [flash, setFlash] = useState(null);
  useEffect(() => {
    const wanted = Number(route.query.m);
    if (!Number.isInteger(wanted) || wanted <= 0) return undefined;
    const timer = setTimeout(() => {
      const found = document.querySelector(`.msg[data-id="${wanted}"]`);
      if (!found) return;
      found.setAttribute("tabindex", "-1");
      found.scrollIntoView({ block: "center", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
      found.focus({ preventScroll: true });
      setFlash(wanted);
    }, 120);   // after the composer's own autofocus, which would otherwise scroll away
    const clear = setTimeout(() => setFlash(null), 3400);
    return () => { clearTimeout(timer); clearTimeout(clear); };
  }, [route.query.m, discussion.id]);

  const refresh = useCallback(() => api.discussion(discussion.id).then((fresh) => {
    setMessages(fresh.messages); setTitle(fresh.title); setStatus(fresh.status); setSources(fresh.sources || []); setRecord(fresh.record || null);
  }, () => {}), [discussion.id]);
  const known = useMemo(() => new Set(sources.map((source) => source.ordinal)), [sources]);
  const titles = useMemo(() => new Map(sources.map((source) => [source.ordinal, source.title])), [sources]);
  const opened = (source) => {  // recorded in the background; the link itself is what opens the source
    api.openSource(discussion.id, source.id).catch(() => {});
    setSources((list) => list.map((entry) => (entry.id === source.id ? { ...entry, opened: true } : entry)));
  };

  useEffect(() => {
    field.current?.focus();
    api.discussionSettings().then((loaded) => { setAutoSend(loaded.auto_send_transcripts === true); setSettings(loaded); }, () => {});
    return () => { if (stop.current) stop.current.abort(); cancelAnimationFrame(frame.current); };
  }, []);

  // ---- the learning record: one request when the owner asks; nothing here ever runs by itself ----
  const makeRecord = () => {
    if (writingRecord) return;
    setWritingRecord(true); setRecordProblem(null); setAnnounce("Writing the learning record");
    api.makeRecord(discussion.id).then(
      (fresh) => { setRecord(fresh); setAnnounce("The learning record is ready"); focusRecord(); },
      (failure) => { setRecordProblem(failure.message); setAnnounce(failure.message); }).finally(() => setWritingRecord(false));
  };
  const removeRecord = () => api.deleteRecord(discussion.id).then(
    () => { setRecord(null); setRecordProblem(null); toast("Learning record deleted. The conversation is unchanged."); setTimeout(() => document.getElementById("make-record")?.focus(), 80); },
    (failure) => toast(failure.message, { error: true }));
  const recordReady = canMakeRecord(messages, busy);
  const recordAction = {
    label: recordActionLabel({ writing: writingRecord, has: record !== null }), writing: writingRecord, disabled: writingRecord || (!record && !recordReady),
    onClick: record ? focusRecord : makeRecord,
    hint: writingRecord ? "" : !record && !recordReady ? "Available once PIA has replied." : record ? "" : "Only when you ask: PIA never makes one by itself.",
  };

  // ---- voice input: tap to record, the transcript lands in the composer to be checked (or is sent, if the owner chose that) ----
  // ---- spoken replies: each sentence is read as soon as it is complete (speak.js); Stop, Esc and a new recording stop it at once ----
  const { state: speakState, speaker, browser } = useSpeaker();
  const speakOn = speakFlag === null ? settings.speak_default === true : speakFlag;
  const canSpeak = discussion.can_speak === true || browser.supported;
  const setSpoken = (value) => {
    setSpeakFlag(value);
    if (!value) speaker.stop({ reason: "toggle" });
    api.patchDiscussion(discussion.id, { speak: value }).catch((failure) => toast(failure.message, { error: true }));
  };
  const stopSpeaking = (event, reason) => speaker.stop({ reason, at: event && event.timeStamp });

  const { state: heard, voice } = useVoice({
    transcribe: (blob, signal) => api.transcribe(blob, discussion.id, signal),
    onTranscript: (text) => {
      if (autoSend && !busy && enabled && !archived) { send(text, "voice"); return; }
      setDraft(text); placed.current = true;
      setAnnounce(""); setTimeout(() => setAnnounce(READY_ANNOUNCEMENT), 60);  // a changed string is what a screen reader reads out
    },
  });
  const recording = heard.phase === "recording";
  const listening = recording || heard.phase === "transcribing";
  useEffect(() => {
    if (heard.phase !== "review" || !placed.current) return;
    placed.current = false;
    const box = field.current;
    if (!box) return;
    grow();
    box.focus();
    box.setSelectionRange(box.value.length, box.value.length);
  }, [heard.phase, heard.transcript]);
  useEffect(() => {  // Esc stops listening (and nothing else: it must not navigate or close anything)
    if (!listening) return undefined;
    const onEscape = (event) => {
      if (event.key !== "Escape") return;
      event.preventDefault(); event.stopPropagation();
      voice.cancel(); setAnnounce("Recording cancelled");
      setTimeout(() => mic.current?.focus(), 80);  // the button is disabled while transcribing; it can take focus once that ends
    };
    window.addEventListener("keydown", onEscape, true);
    return () => window.removeEventListener("keydown", onEscape, true);
  }, [listening]);
  const tapMic = (event) => {
    if (recording) { voice.stop(); return; }
    if (speaker.speaking) stopSpeaking(event, "record");   // starting to talk silences PIA first
    if (busy || !enabled || archived) return;
    if (needsReplaceConfirm(voice.state, draft)) { setAskReplace(true); return; }
    voice.start();
  };

  useEffect(() => {  // Esc stops the voice and nothing else: the text keeps streaming, nothing closes or navigates (recording has its own Esc, above)
    if (!speakState.speaking || listening) return undefined;
    const onEscape = (event) => {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      if (document.querySelector('[role="dialog"], [role="alertdialog"], [role="menu"], #rename')) return;
      event.preventDefault(); event.stopPropagation();
      stopSpeaking(event, "esc");
    };
    window.addEventListener("keydown", onEscape, true);
    return () => window.removeEventListener("keydown", onEscape, true);
  }, [speakState.speaking, listening]);

  const nearBottom = () => document.documentElement.scrollHeight - (scrollY + innerHeight) < FOLLOW_PX;
  const follow = () => { if (nearBottom()) scrollTo({ top: document.documentElement.scrollHeight }); };
  useEffect(follow, [messages.length, live === ""]);

  const grow = () => {
    const box = field.current;
    if (!box) return;
    box.style.height = "auto";
    const lineHeight = parseFloat(getComputedStyle(box).lineHeight) || 24;
    box.style.height = Math.min(box.scrollHeight, lineHeight * COMPOSER_MAX_LINES + 16) + "px";
  };

  // One turn, whether a new message or Try again: `start(onEvent, signal)` opens the stream.
  const turn = async (start, pending) => {
    setProblem(null); setPhase("waiting"); setLine("Thinking…"); setLive("");
    announced.current = 0;
    const controller = new AbortController();
    stop.current = controller;
    let streamed = "";
    let final = null;
    let failure = null;
    const spoken = speakOn && enabled;
    if (spoken) speaker.begin({ voice: settings.voice, sentAt: performance.now() }); else speaker.stop({ quiet: true });
    const show = () => { frame.current = 0; setLive(streamed); follow(); };
    // The voice is fed from a timer, not the animation frame: a tab in the background draws no frames, and a reply being listened to must keep speaking.
    let lastFeed = 0;
    let feedTimer = 0;
    const feedNow = () => { feedTimer = 0; lastFeed = performance.now(); speaker.feed(streamed); };
    const queueFeed = () => {
      if (!spoken) return;
      const wait = 40 - (performance.now() - lastFeed);
      if (wait <= 0) feedNow(); else if (!feedTimer) feedTimer = setTimeout(feedNow, wait);
    };
    const onEvent = (name, data) => {
      if (name === "owner" && pending) setMessages((list) => list.map((m) => (m.id === pending.id ? data : m)));
      else if (name === "status") { setLine(data.detail || ""); if (data.stage === "waiting") setAnnounce(data.detail || ""); }
      else if (name === "sources") {
        setSources((list) => mergeSources(list, data.sources));
        if (data.sources && data.sources.length) setAnnounce(`${plural(data.sources.length, "source")} found`);
      }
      else if (name === "delta") {
        if (sentAt.current) {  // the first words of the reply to a spoken message (SPEC 9.1 instrumentation)
          voiceMark("first-delta");
          const lastTiming = timings[timings.length - 1];
          if (lastTiming) lastTiming.sendToFirstDeltaMs = Math.round(performance.now() - sentAt.current);
          sentAt.current = 0;
        }
        streamed += data.text;
        setPhase("streaming"); setLine("Writing…");
        if (!frame.current) frame.current = requestAnimationFrame(show);
        queueFeed();
        const done = streamed.split(/\n{2,}/).length - 1;  // paragraphs that are finished
        if (done > announced.current) { announced.current = done; setAnnounce(streamed.split(/\n{2,}/)[done - 1]); }
      } else if (name === "done") final = data.message;
      else if (name === "title") setTitle(data.title);
      else if (name === "error") failure = data;
    };
    let thrown = null;
    let result = { aborted: false };
    try {
      result = await start(onEvent, controller.signal);
    } catch (error) {
      thrown = error;
    }
    cancelAnimationFrame(frame.current); frame.current = 0;
    stop.current = null;
    clearTimeout(feedTimer);
    if (spoken) speaker.finish(streamed, { complete: Boolean(final) });   // the tail of the reply is read too, from the text as it streamed (the saved text may differ in its markers)
    setPhase("idle"); setLine(""); setLive("");
    const refused = thrown && (pending ? !pending.sent : thrown.status > 0);  // nothing was saved: busy, invalid, no model, offline
    if (refused) {
      if (pending) { setMessages((list) => list.filter((m) => m.id !== pending.id)); setDraft(pending.content); if (pending.transcript) voice.restore(pending.transcript); }
      setProblem({ message: thrown.message, retryable: false });
      return;
    }
    if (final) {
      setMessages((list) => [...list, final]);
      setAnnounce(final.content.split(/\n{2,}/).pop());
      refresh();  // picks up any source the stream did not carry
    } else if (result.aborted) {
      if (streamed.trim()) setMessages((list) => [...list, { id: `local-${(counter.current += 1)}`, role: "assistant", content: streamed, status: "interrupted", input_mode: "text" }]);
      setTimeout(refresh, 700);  // the server saves the stopped reply a moment after the connection closes
    } else {
      if (failure) setProblem({ message: failure.message, retryable: failure.retryable });
      else if (thrown) setProblem({ message: thrown.message, retryable: true });
      await refresh();
    }
  };

  // `forced` is "voice" for a transcript sent without review; otherwise the message is a spoken one only while the composer still holds the transcript.
  const send = (text, forced) => {
    const clean = text.trim();
    if (!clean || busy || !enabled || archived) return;
    const mode = forced || inputModeFor(voice.state, text);
    counter.current += 1;
    const pending = { id: `tmp-${counter.current}`, role: "owner", content: clean, input_mode: mode, status: "complete", transcript: mode === "voice" ? voice.state.transcript || clean : "" };
    setMessages((list) => [...list, pending]);
    setDraft(""); requestAnimationFrame(grow);
    voice.sent();
    if (mode === "voice") { voiceMark("send"); sentAt.current = performance.now(); } else sentAt.current = 0;
    turn((onEvent, signal) => api.sendMessage(discussion.id, clean, mode, (name, data) => { if (name === "owner") pending.sent = true; onEvent(name, data); }, signal), pending);
  };
  const retry = () => { if (!busy) turn((onEvent, signal) => api.retryReply(discussion.id, onEvent, signal), null); };
  const halt = (event) => { speaker.stop({ reason: "stop-button", at: event && event.timeStamp }); if (stop.current) stop.current.abort(); };

  const onKey = (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) { event.preventDefault(); send(draft); }
  };
  const submit = (event) => { event.preventDefault(); if (busy) halt(event); else send(draft); };

  const saveName = (event) => {
    event.preventDefault();
    const next = rename.trim();
    if (!next || next === title) { setRenaming(false); return; }
    api.patchDiscussion(discussion.id, { title: next }).then((fresh) => { setTitle(fresh.title); setRenaming(false); }, (failure) => toast(failure.message, { error: true }));
  };
  const archive = (next) => api.patchDiscussion(discussion.id, { status: next }).then(
    (fresh) => { setStatus(fresh.status); toast(next === "archived" ? "Archived. It is hidden from the item's menu, and nothing was removed." : "Restored"); },
    (failure) => toast(failure.message, { error: true }));
  const choose = (value) => { if (value === "rename") { setRename(title); setRenaming(true); } else if (value === "archive") archive("archived"); else if (value === "unarchive") archive("active"); else if (value === "delete") del.ask({ id: discussion.id, title }); };

  const anchor = discussion.anchor || {};
  const unanswered = !busy && last && last.role === "owner" && !String(last.id).startsWith("tmp-");
  const suggestions = messages.length === 0 && !busy ? discussion.suggested || [] : [];
  const meta = [startedFrom(anchor.kind), dateTime(discussion.created_at).replace(/, .*$/, ""), plural(messages.length, "message")].join("  ·  ");

  return html`<div class="page discuss-page">
    <div class="discuss">
        <header class="discuss-head">
          ${renaming
            ? html`<form class="rename" onSubmit=${saveName}><label class="sr" for="rename">Title</label>
                <input id="rename" class="field big" value=${rename} maxlength="200" autofocus onInput=${(event) => setRename(event.target.value)}
                  onKeyDown=${(event) => event.key === "Escape" && (event.stopPropagation(), setRenaming(false))} />
                <button class="btn small primary" type="submit">Save</button><button class="btn small quiet" type="button" onClick=${() => setRenaming(false)}>Cancel</button></form>`
            : html`<h1>${title}</h1>`}
          <div class="discuss-meta"><span class="meta">${meta}</span>
            <${Menu} label="More" align="left" className="quiet" items=${[
              { value: "rename", label: "Rename", action: true },
              { value: archived ? "unarchive" : "archive", label: archived ? "Restore from archive" : "Archive", action: true },
              { value: "delete", label: "Delete…", action: true }]} onSelect=${choose} />
          </div>
        </header>

        <${Margin} discussion=${{ ...discussion, title }} route=${route} sources=${sources} onOpen=${opened} record=${enabled ? recordAction : null} spoken=${canSpeak ? { on: speakOn, set: setSpoken } : null} />

        <section class="messages" aria-label="Conversation">
          ${messages.map((message, index) => html`<${Message} key=${message.id} message=${message} last=${index === messages.length - 1} busy=${busy} onRetry=${retry} known=${known} titles=${titles} target=${flash === message.id} />`)}
          ${phase === "streaming" && live && html`<${Streaming} text=${live} known=${known} titles=${titles} />`}
          ${unanswered && html`<div class="fail"><div class="callout">PIA did not finish replying to this. <button class="btn small" onClick=${retry}>Try again</button></div></div>`}
          ${suggestions.length > 0 && html`<div class="suggested" role="group" aria-label="Ways to start"><span>Ways to start</span>
            ${suggestions.map((text) => html`<${Chip} onClick=${() => { voice.clear(); setDraft(text); field.current?.focus(); requestAnimationFrame(grow); }}>${text}<//>`)}</div>`}
          <${RecordSection} record=${record} writing=${writingRecord} problem=${recordProblem} sources=${sources} known=${known} titles=${titles} anchorTitle=${anchor.title}
            onCite=${showSource} onMake=${makeRecord} onDelete=${removeRecord} />
        </section>
        <div class="sr" aria-live="polite" aria-atomic="true">${announce}</div>

        <div class="composer-wrap">
          ${problem && html`<${ErrorNote} message=${problem.message} retry=${problem.retryable && last && last.role === "owner" ? retry : undefined} />`}
          ${!enabled && html`<div class="callout">Discussions needs a model, and none is configured. Add a Groq key to turn it on; your existing discussions can still be read.</div>`}
          ${heard.hint && html`<div class="callout voice-hint" role="status"><span>${heard.hint}</span><button class="textlink" type="button" onClick=${() => voice.dismiss()}>Dismiss</button></div>`}
          ${askReplace && html`<${InlineConfirm} message=${REPLACE_QUESTION} confirmLabel="Replace" onConfirm=${() => { setAskReplace(false); voice.start(); }}
            onCancel=${() => { setAskReplace(false); field.current?.focus(); }} />`}
          ${archived && html`<div class="callout">This discussion is archived. <button class="textlink" onClick=${() => archive("active")}>Restore it</button> to continue.</div>`}
          <form class="composer" onSubmit=${submit}>
            <label class="sr" for="composer">Your message</label>
            <textarea id="composer" ref=${field} rows="1" value=${draft} disabled=${!enabled || archived} maxlength="8000" hidden=${listening}
              placeholder=${matchMedia("(max-width: 599px)").matches ? "Ask or disagree…" : "Ask, disagree or go off on a tangent…"} onInput=${(event) => { setDraft(event.target.value); voice.edit(event.target.value); grow(); }} onKeyDown=${onKey}></textarea>
            ${listening && html`<${RecordingBar} phase=${heard.phase} voice=${voice} />`}
            <${MicButton} innerRef=${mic} phase=${heard.phase} autoSend=${autoSend} disabled=${busy || !enabled || archived} onClick=${tapMic} />
            ${busy
              ? html`<button class="btn" type="submit" aria-label="Stop writing">Stop</button>`
              : html`<button class="btn primary" type="submit" disabled=${!draft.trim() || !enabled || archived || listening}>Send</button>`}
          </form>
          ${heard.phase === "review" && draft.trim() && html`<${ReviewNote} />`}
          <div class="status-row"><p class="status-line">${line}</p><${SpeakingControl} state=${speakState} onStop=${(event) => stopSpeaking(event, "button")} /></div>
          <p class="hint">Enter sends, Shift+Enter adds a line.</p>
        </div>
    </div>
    ${del.dialog}
    ${debugEnabled() && html`<${VoiceDebug} />`}
    ${debugEnabled() && html`<${SpeechDebug} />`}
  </div>`;
}

export function Discuss({ id, boot, route }) {
  const load = useLoad(() => api.discussion(id), [id]);
  if (!Number.isInteger(id)) return html`<div class="page"><${Empty} title="Discussion not found">The link may be out of date. <a class="textlink" href="#/">Go to Today</a>.<//></div>`;
  if (load.loading && !load.data) return html`<div class="page"><${Skeleton} rows=${4} /></div>`;
  if (load.error) {
    return html`<div class="page">${/no such discussion/i.test(load.error)
      ? html`<${Empty} title="Discussion not found">It may have been deleted. <a class="textlink" href="#/">Go to Today</a>.<//>`
      : html`<${ErrorNote} message=${load.error} retry=${load.reload} />`}</div>`;
  }
  return html`<${Conversation} key=${load.data.id} discussion=${load.data} boot=${boot} route=${route} />`;
}
