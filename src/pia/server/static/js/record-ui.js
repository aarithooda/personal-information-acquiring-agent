// The learning record section below the conversation (SPEC 6.4). Everything the model wrote goes through markup.js (safe) or text nodes.
import { html, useEffect, useRef, useState } from "../vendor/preact-htm.js";
import { ErrorNote, InlineConfirm, toast } from "./ui.js";
import { Markup } from "./markup.js";
import { SECTIONS, recordMarkdown, staleNote } from "./record-logic.js";
import { fullDate } from "./util.js";

// The clipboard API needs a secure page (PIA may be open over plain http on a home network) and the browser's say-so; without it, the old
// way (select a hidden text box and copy) still works from a click.
function copyText(text) {
  const fallback = () => new Promise((resolve, reject) => {
    const box = document.createElement("textarea");
    box.value = text; box.setAttribute("readonly", ""); box.setAttribute("aria-hidden", "true");
    box.style.cssText = "position:fixed;top:0;left:-9999px;opacity:0";
    document.body.appendChild(box); box.select();
    let ok = false;
    try { ok = document.execCommand("copy"); } catch { ok = false; }
    box.remove();
    if (ok) resolve(); else reject(new Error("copy refused"));
  });
  if (navigator.clipboard && navigator.clipboard.writeText) return navigator.clipboard.writeText(text).catch(fallback);
  return fallback();
}

// The record is rendered from fields, not one blob: a concept's name is a bold line, its explanation a short paragraph, and so on.
function Body({ record, known, titles, onCite }) {
  const text = (value) => html`<${Markup} text=${value} known=${known} titles=${titles} onCite=${onCite} />`;
  return html`${SECTIONS.map(([key, title]) => {
    const list = record[key] || [];
    if (!list.length) return null;
    return html`<section class=${"rec-sec rec-" + key} aria-labelledby=${"rec-h-" + key}>
      <h3 id=${"rec-h-" + key}>${title}</h3>
      ${key === "key_concepts" && html`<dl class="rec-concepts">${list.map((c) => html`<div key=${c.name}><dt>${c.name}</dt><dd>${text(c.explanation)}</dd></div>`)}</dl>`}
      ${key === "explanations" && html`<div class="rec-qa">${list.map((e) => html`<div key=${e.question}><p class="q">${e.question}</p>${text(e.answer)}</div>`)}</div>`}
      ${(key === "conclusions" || key === "open_questions") && html`<ul>${list.map((line) => html`<li key=${line}>${text(line)}</li>`)}</ul>`}
      ${key === "related_topics" && html`<ul class="rec-topics">${list.map((topic) => html`<li key=${topic}>${topic}</li>`)}</ul>`}
      ${key === "next_steps" && html`<ul>${list.map((step) => html`<li key=${step.text}>${text(step.source ? `${step.text} [${step.source}]` : step.text)}</li>`)}</ul>`}
    </section>`;
  })}`;
}

// `state`: { record, writing, problem } from the page; the page owns the calls so the margin button and this section agree.
export function RecordSection({ record, writing, problem, sources, known, titles, anchorTitle, onCite, onMake, onDelete }) {
  const head = useRef(null);
  const [asking, setAsking] = useState(false);
  useEffect(() => { setAsking(false); }, [record && record.created_at]);
  if (!record && !writing && !problem) return null;
  const copy = () => {
    const text = recordMarkdown(record, sources, { dateLabel: fullDate(record.created_at), anchorTitle });
    const done = () => toast("Learning record copied as Markdown");
    const failed = () => toast("Could not copy. Select the text instead.", { error: true });
    copyText(text).then(done, failed);
  };
  return html`<section class="record" id="learning-record" aria-label="Learning record">
    ${problem && html`<${ErrorNote} message=${problem} retry=${writing ? undefined : onMake} />`}
    ${writing && html`<p class="record-writing" role="status">Writing the learning record from this conversation. This takes about ten seconds.</p>`}
    ${record && html`<div class=${writing ? "record-body writing" : "record-body"}>
      <header class="record-head">
        <h2 ref=${head} tabindex="-1" id="record-title">Learning record</h2>
        <span class="meta">${fullDate(record.created_at)}</span>
      </header>
      <p class="record-title">${record.title}</p>
      <${Body} record=${record} known=${known} titles=${titles} onCite=${onCite} />
      ${record.stale && html`<p class="callout stale" role="status">${staleNote(record)}</p>`}
      <div class="record-acts">
        ${record.stale && html`<button class="btn small primary" type="button" disabled=${writing} onClick=${onMake}>Regenerate</button>`}
        <button class="btn small" type="button" onClick=${copy}>Copy as Markdown</button>
        <button class="btn small quiet" type="button" disabled=${writing} onClick=${() => setAsking(true)}>Delete</button>
      </div>
      ${asking && html`<${InlineConfirm} message="Delete this learning record? The conversation and what PIA learned from it stay as they are." confirmLabel="Delete record"
        onConfirm=${() => { setAsking(false); onDelete(); }} onCancel=${() => setAsking(false)} />`}
    </div>`}
  </section>`;
}

export function focusRecord() {
  requestAnimationFrame(() => {
    const heading = document.getElementById("record-title");
    const target = heading || document.getElementById("learning-record");
    if (!target) return;
    target.scrollIntoView({ block: "start", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
    target.focus({ preventScroll: true });
  });
}
