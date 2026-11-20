// Interests > Learning: everything PIA believes about what the owner has explored and understood, with the evidence, and the controls to
// correct it, remove it or pause it (SPEC 6.5, 6.6). Pure display and calls to /api/learning*; nothing here touches an item's read state.
import { html, useState } from "../vendor/preact-htm.js";
import { api } from "./api.js";
import { Empty, ErrorNote, Icon, Menu, Skeleton, Toggle, itemHref, toast, useLoad } from "./ui.js";
import { buildRoute } from "./util.js";
import { inGroup, leadEvidence, minutesText, shortDate } from "./learning-logic.js";

const fail = (error) => toast(error.message, { error: true });

export const GROUPS = [
  { key: "understood", title: "Showed understanding", open: true },
  { key: "discussed", title: "Discussed" },
  { key: "asked", title: "Asked about" },
  { key: "corrected", title: "Corrected misunderstandings" },
  { key: "connections", title: "Connections" },
  { key: "met", title: "Met or read about" },
];

const KIND_WORDS = {
  understood: "Showed understanding", discussed: "Discussed", asked: "Asked", misconception: "Corrected", connected: "Connected",
  read: "Read", encountered: "Opened an article", resource_opened: "Opened a source",
};
const LEVEL_WORDS = { understood: "Showed understanding", discussed: "Discussed", asked: "Asked about", read: "Read about", encountered: "Came across", not_understood: "Not yet", noted: "Noted" };
const CORRECT = [{ value: "understood", label: "I understand this" }, { value: "not_understood", label: "I don't understand this yet" }, { value: "auto", label: "Let PIA decide" }];

function EvidenceLink({ event, route }) {
  if (event.discussion_id && event.message_id) return html`<a class="textlink" href=${buildRoute(["discuss", String(event.discussion_id)], { m: event.message_id })}>${event.discussion_title ? `“${event.discussion_title}”` : "the discussion"}</a>`;
  if (event.item_id) return html`<a class="textlink" href=${itemHref(route, event.item_id)}>${event.item_title || "the article"}</a>`;
  return null;
}

function Evidence({ concept, event, route, onRemove }) {
  return html`<li class="evidence">
    <span class="what"><b>${KIND_WORDS[event.kind] || event.kind}</b>${event.other ? html` with ${event.other}` : ""} <span class="when">${shortDate(event.created_at)}</span>
      ${event.note && html`<span class="note">${event.note}</span>`}
      <span class="from"><${EvidenceLink} event=${event} route=${route} /></span></span>
    <button class="btn small quiet" aria-label=${`Remove this evidence about ${concept.name}`} onClick=${() => onRemove(event)}>Remove</button>
  </li>`;
}

function Concept({ concept, groupKey, route, onCorrect, onHide, onRemoveEvidence }) {
  const [open, setOpen] = useState(false);
  const lead = leadEvidence(concept, groupKey);
  const id = `concept-${groupKey}-${concept.id}`;
  return html`<li class="concept">
    <div class="crow">
      <button class="expand" aria-expanded=${open} aria-controls=${id} onClick=${() => setOpen(!open)}><${Icon} name="down" size=${14} /><span class="sr">${open ? "Hide" : "Show"} evidence for </span><b>${concept.name}</b></button>
      <span class=${"level " + concept.level}>${concept.by_owner ? (concept.level === "understood" ? "You say you understand this" : "You say not yet") : LEVEL_WORDS[concept.level] || ""}</span>
      ${concept.corrected_at && html`<span class="level corrected">Corrected ${shortDate(concept.corrected_at)}</span>`}
      <span class="cacts"><${Menu} label="Correct" align="left" value=${concept.override || "auto"} items=${CORRECT} onSelect=${(value) => onCorrect(concept, value === "auto" ? null : value)} />
        <button class="btn small quiet" aria-label=${`Remove ${concept.name} from what PIA has noticed`} onClick=${() => onHide(concept)}>Remove</button></span>
    </div>
    ${lead && html`<p class="quote">${lead.note ? `“${lead.note}” ` : ""}<span class="from"><${EvidenceLink} event=${lead} route=${route} /> ${lead.created_at ? html`<span class="when">${shortDate(lead.created_at)}</span>` : ""}</span></p>`}
    ${open && html`<ul class="evidence-list" id=${id} aria-label=${`Evidence for ${concept.name}`}>${concept.events.map((event) => html`<${Evidence} key=${event.id} concept=${concept} event=${event} route=${route} onRemove=${onRemoveEvidence} />`)}</ul>`}
  </li>`;
}

export function PauseLearning({ paused, onChange }) {
  return html`<div class="pause-learning"><${Toggle} checked=${paused} onChange=${onChange} label="Pause learning" />
    <p class="pause-note">${paused
      ? "Learning is paused. PIA is not noting what you read or discuss, is not reading your discussions for ideas, and tells the assistant nothing about what you know. What it already noted stays below until you remove it."
      : "PIA will stop noting what you explore until you resume: no reading time, no ideas from discussions, and nothing about your familiarity goes into a discussion. Resuming does not fill in the paused time."}</p></div>`;
}

function Articles({ title, rows, route, kind, onRemove }) {
  if (!rows.length) return null;
  return html`<details class="disclose articles"><summary>${title} (${new Set(rows.map((row) => row.item_id)).size})</summary>
    <ul class="article-list">${rows.map((row) => html`<li><span class="what"><a class="textlink" href=${itemHref(route, row.item_id)}>${row.title}</a>
        <span class="meta inline">${kind === "read" ? minutesText(row.seconds) : "Discussed"} · ${shortDate(row.created_at)}${kind === "discussed" && row.discussion_id ? html` · <a class="textlink" href=${buildRoute(["discuss", String(row.discussion_id)])}>${row.discussion_title ? `“${row.discussion_title}”` : "the discussion"}</a>` : ""}</span></span>
        <button class="btn small quiet" aria-label=${`Remove this record for ${row.title}`} onClick=${() => onRemove(row)}>Remove</button></li>`)}</ul></details>`;
}

export function LearningTab({ route }) {
  const { data, error, reload, patch } = useLoad(() => api.learning(), []);
  if (error) return html`<${ErrorNote} message=${error} retry=${reload} />`;
  if (!data) return html`<${Skeleton} rows=${4} />`;

  const correct = (concept, override) => {
    api.setConceptOverride(concept.id, override).then(() => {
      toast(override === "understood" ? `Noted: you understand ${concept.name}.` : override === "not_understood" ? `Noted: ${concept.name} is not clear yet.` : `PIA will decide about ${concept.name} again.`);
      reload();
    }, fail);
  };
  const hide = (concept) => api.hideConcept(concept.id).then(() => {
    reload();
    toast(`Removed ${concept.name}.`, { undo: () => api.restoreConcept(concept.id).then(reload, fail) });
  }, fail);
  const removeEvidence = (event) => api.removeEvidence(event.id).then(() => {
    reload();
    toast("Evidence removed.", { undo: () => api.restoreEvidence(event.id).then(reload, fail) });
  }, fail);
  const removeArticle = (row) => api.removeArticleEvidence(row.id).then(() => {
    reload();
    toast("Removed.", { undo: () => api.restoreArticleEvidence(row.id).then(reload, fail) });
  }, fail);
  const setPaused = (paused) => {
    patch((current) => ({ ...current, paused }));
    api.setLearningPaused(paused).then(() => toast(paused ? "Learning paused." : "Learning resumed."), (failure) => { fail(failure); reload(); });
  };

  const empty = data.concepts.length === 0 && data.articles.read.length === 0 && data.articles.discussed.length === 0;
  return html`<div>
    <section class="panel"><h2>What PIA has noticed about your learning</h2>
      <p class="hint">Reading time and discussions leave notes here, each pointing at what it came from. Correct a level, remove a note, or pause the whole thing. PIA's read and unread marks on items are separate and never change because of anything on this page.</p>
      <${PauseLearning} paused=${data.paused} onChange=${setPaused} /></section>
    ${empty
      ? html`<${Empty} title="Nothing noted yet">Read an article for a minute, or talk one through and leave the discussion for ten minutes. What PIA notices appears here.<//>`
      : html`<section class="panel learning-groups">
        ${GROUPS.map((group) => {
          const rows = data.concepts.filter((concept) => inGroup(concept, group.key));
          if (!rows.length) return html`<p class="empty-group" key=${group.key}>${group.title} (0)</p>`;
          return html`<details class="disclose learn-group" key=${group.key} open=${Boolean(group.open)}><summary>${group.title} (${rows.length})</summary>
            <ul class="concept-list">${rows.map((concept) => html`<${Concept} key=${concept.id} concept=${concept} groupKey=${group.key} route=${route} onCorrect=${correct} onHide=${hide} onRemoveEvidence=${removeEvidence} />`)}</ul></details>`;
        })}</section>
        <section class="panel"><${Articles} title="Articles read" kind="read" rows=${data.articles.read} route=${route} onRemove=${removeArticle} />
          <${Articles} title="Articles discussed" kind="discussed" rows=${data.articles.discussed} route=${route} onRemove=${removeArticle} />
          ${!data.articles.read.length && !data.articles.discussed.length && html`<p class="hint">No articles recorded as read or discussed yet. An article counts as read after you spend about a minute with its text open, and as discussed once you send a message about it.</p>`}</section>`}
  </div>`;
}
