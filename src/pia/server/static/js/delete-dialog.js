// The one deletion dialog for a discussion (SPEC 6.7), used by the discussion page and by the Library row menu.
// An alertdialog in the floating layer: focus is trapped, Cancel has focus when it opens, Escape cancels.
import { html, useEffect, useMemo, useRef, useState } from "../vendor/preact-htm.js";
import { api } from "./api.js";
import { createDeleteFlow, impactSummary } from "./delete-flow.js";
import { toast, useOverlay } from "./ui.js";

function DeleteDialog({ discussion, impact, busy, onCancel, onConfirm }) {
  const box = useRef(null);
  const cancel = useRef(null);
  useOverlay("dialog", onCancel, box);
  useEffect(() => { cancel.current?.focus(); }, []);
  const said = impact ? impactSummary(impact) : null;
  return html`<div class="palette-wrap" onClick=${(event) => event.target === event.currentTarget && onCancel()}>
    <div class="palette dialog" role="alertdialog" aria-modal="true" aria-labelledby="del-h" aria-describedby="del-b" tabindex="-1" ref=${box}>
      <div class="dialog-body" id="del-b">
        <h2 id="del-h">Delete this discussion?</h2>
        <p class="dialog-name">${discussion.title}</p>
        ${!said ? html`<p>Checking what this would remove…</p>` : html`
          <p>${said.lead}</p>
          ${said.nothing ? html`<p>PIA has not learned anything from it yet.</p>` : html`
            <p>It also deletes what PIA learned from it:</p>
            <ul class="dialog-list">${said.learned.map((text) => html`<li>${text}</li>`)}</ul>
            <p>Concepts you have also explored elsewhere keep that other evidence. Reading time recorded for the article is kept.</p>`}
          <p><b>This cannot be undone.</b></p>`}
      </div>
      <div class="dialog-acts">
        <button class="btn" ref=${cancel} onClick=${onCancel}>Cancel</button>
        <button class="btn danger" disabled=${!said || busy} onClick=${onConfirm}>${said ? said.button : "Delete discussion"}</button>
      </div>
    </div>
  </div>`;
}

// `const del = useDeleteDiscussion(onDeleted)`; call `del.ask({ id, title })` and render `del.dialog` somewhere in the page.
export function useDeleteDiscussion(onDeleted) {
  const [state, setState] = useState({ open: false, discussion: null, impact: null, busy: false });
  const latest = useRef(onDeleted);
  latest.current = onDeleted;
  const flow = useMemo(() => createDeleteFlow(api, {
    onChange: setState, onDeleted: (discussion) => { toast("Discussion deleted"); latest.current(discussion); }, onError: (message) => toast(message, { error: true }),
  }), []);
  const dialog = state.open ? html`<${DeleteDialog} discussion=${state.discussion} impact=${state.impact} busy=${state.busy} onCancel=${() => flow.cancel()} onConfirm=${() => flow.confirm()} />` : null;
  return { ask: (discussion) => flow.ask(discussion), dialog };
}
