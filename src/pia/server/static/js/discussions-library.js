// Library › Discussions: every discussion, searchable, with Rename, Archive and Delete… on each row.
// Titles and anchors are model- or owner-written text and are rendered only as text nodes.
import { html, useCallback, useEffect, useRef, useState } from "../vendor/preact-htm.js";
import { api } from "./api.js";
import { useDeleteDiscussion } from "./delete-dialog.js";
import { Empty, ErrorNote, Menu, Skeleton, Toggle, toast } from "./ui.js";
import { plural, timeAgo } from "./util.js";

const PAGE = 30;
const SEARCH_DELAY_MS = 250;

export function useDiscussions({ q, archived }) {
  const turn = useRef(0);
  const [state, setState] = useState({ rows: [], total: 0, loading: true, error: null });
  const load = useCallback(async (offset) => {
    const mine = ++turn.current;
    setState((current) => ({ ...current, loading: true, error: null }));
    try {
      const page = await api.discussions({ q, status: archived ? "all" : "active", limit: PAGE, offset });
      if (mine !== turn.current) return;
      setState((current) => ({ rows: offset ? [...current.rows, ...page.discussions] : page.discussions, total: page.total, loading: false, error: null }));
    } catch (failure) {
      if (mine === turn.current) setState((current) => ({ ...current, loading: false, error: failure.message }));
    }
  }, [q, archived]);
  useEffect(() => { setState((current) => ({ ...current, rows: [], loading: true })); load(0); }, [q, archived]);
  const patch = useCallback((id, change) => setState((current) => ({ ...current, rows: current.rows.map((row) => (row.id === id ? { ...row, ...change } : row)) })), []);
  const remove = useCallback((id) => setState((current) => ({ ...current, rows: current.rows.filter((row) => row.id !== id), total: Math.max(0, current.total - 1) })), []);
  return { ...state, patch, remove, more: () => load(state.rows.length), reload: () => load(0) };
}

function DiscussionRow({ row, onRename, onArchive, onDelete }) {
  const [renaming, setRenaming] = useState(false);
  const [name, setName] = useState(row.title);
  const archivedRow = row.status === "archived";
  const meta = [row.message_count ? plural(row.message_count, "message") : "No messages yet", timeAgo(row.last_message_at), row.has_record ? "Record" : "", archivedRow ? "Archived" : ""].filter(Boolean).join("  ·  ");
  const save = (event) => {
    event.preventDefault();
    const next = name.trim();
    setRenaming(false);
    if (next && next !== row.title) onRename(row, next);
  };
  return html`<li class=${"line disc" + (archivedRow ? " read" : "")} data-id=${row.id}>
    <div class="t">
      ${renaming
        ? html`<form class="rename" onSubmit=${save}><label class="sr" for=${"rn-" + row.id}>Title</label>
            <input id=${"rn-" + row.id} class="field compact" value=${name} maxlength="200" autofocus onInput=${(event) => setName(event.target.value)}
              onKeyDown=${(event) => event.key === "Escape" && (event.stopPropagation(), setRenaming(false))} />
            <button class="btn small primary" type="submit">Save</button><button class="btn small quiet" type="button" onClick=${() => setRenaming(false)}>Cancel</button></form>`
        : html`<a href=${"#/discuss/" + row.id}>${row.title}</a>`}
      <small>from  ${row.anchor && row.anchor.title}</small>
    </div>
    <span class="dmeta">${meta}</span>
    <${Menu} label="More" className="quiet disc-menu" items=${[
      { value: "rename", label: "Rename", action: true },
      { value: archivedRow ? "unarchive" : "archive", label: archivedRow ? "Restore from archive" : "Archive", action: true },
      { value: "delete", label: "Delete…", action: true }]}
      onSelect=${(value) => { if (value === "rename") { setName(row.title); setRenaming(true); } else if (value === "delete") onDelete(row); else onArchive(row, value === "archive"); }} />
  </li>`;
}

export function DiscussionsTab({ onTotal }) {
  const [draft, setDraft] = useState("");
  const [q, setQ] = useState("");
  const [archived, setArchived] = useState(false);
  useEffect(() => { const timer = setTimeout(() => setQ(draft.trim()), SEARCH_DELAY_MS); return () => clearTimeout(timer); }, [draft]);
  const list = useDiscussions({ q, archived });
  useEffect(() => { if (!list.loading && !list.error && !q && !archived) onTotal(list.total); }, [list.total, list.loading, q, archived]);
  const del = useDeleteDiscussion((row) => list.remove(row.id));

  const rename = (row, title) => api.patchDiscussion(row.id, { title }).then(
    (fresh) => list.patch(row.id, { title: fresh.title }), (failure) => toast(failure.message, { error: true }));
  const archive = (row, on) => api.patchDiscussion(row.id, { status: on ? "archived" : "active" }).then(
    (fresh) => {
      if (on && !archived) list.remove(row.id); else list.patch(row.id, { status: fresh.status });
      toast(on ? "Archived. Nothing was removed; show archived to see it." : "Restored");
    }, (failure) => toast(failure.message, { error: true }));

  let body;
  if (list.error) body = html`<${ErrorNote} message=${list.error} retry=${list.reload} />`;
  else if (list.loading && !list.rows.length) body = html`<${Skeleton} rows=${3} />`;
  else if (!list.rows.length && q) body = html`<${Empty} title=${`Nothing matches “${q}”`}>Try fewer or different words. Search covers titles and everything said in a discussion.<//>`;
  else if (!list.rows.length) body = html`<${Empty} title="No discussions yet">Open anything you are reading and choose Discuss.<//>`;
  else body = html`<ul class="feed">${list.rows.map((row) => html`<${DiscussionRow} key=${row.id} row=${row} onRename=${rename} onArchive=${archive} onDelete=${(r) => del.ask({ id: r.id, title: r.title })} />`)}</ul>
    ${list.rows.length < list.total && html`<div class="more"><button class="btn" disabled=${list.loading} onClick=${list.more}>${list.loading ? "Loading…" : "Show more"}</button></div>`}`;

  return html`<div>
    <div class="form-row disc-tools">
      <label class="sr" for="disc-q">Search discussions</label>
      <input id="disc-q" type="search" class="field" value=${draft} placeholder="Search discussions" autocomplete="off" onInput=${(event) => setDraft(event.target.value)} />
      <${Toggle} checked=${archived} onChange=${setArchived} label="Show archived" />
    </div>
    <h2 class="sr">Discussions</h2>
    ${body}
    ${del.dialog}
  </div>`;
}
