// Deleting a discussion, as logic with no DOM so Node can test it (tests/test_discuss_m2.py).
// The rule (docs/discussions/SPEC.md, 6.7): nothing is deleted until the owner has seen what would go and confirmed.
// `ask` only reads the impact; `cancel` changes nothing; `confirm` is the one path that calls DELETE, with confirm=true.

import { plural } from "./util.js";

const joinAnd = (parts) => (parts.length < 2 ? parts.join("") : `${parts.slice(0, -1).join(", ")} and ${parts[parts.length - 1]}`);

// What the dialog says, from GET /api/discussions/:id/deletion-impact. Lines with a zero count are left out.
export function impactSummary(impact) {
  const lead = ["the conversation (" + plural(impact.messages, "message") + ")"];
  if (impact.sources) lead.push(`its ${plural(impact.sources, "source")}`);
  if (impact.has_record) lead.push("its learning record");
  const explored = impact.explored ?? impact.discussed + impact.asked;
  const learned = [];
  if (impact.understood) learned.push(`${plural(impact.understood, "concept")} you showed understanding of`);
  const middle = [explored ? `${plural(explored, "concept")} discussed or asked about` : "", impact.misconceptions ? plural(impact.misconceptions, "corrected misunderstanding") : ""].filter(Boolean);
  if (middle.length) learned.push(middle.join(", "));
  if (impact.connections) learned.push(plural(impact.connections, "connection") + " between concepts");
  const discussed = (impact.items_discussed || []).map((item) => `that you discussed “${item.title}”`);
  const nothing = learned.length === 0 && discussed.length === 0;
  return { lead: `This deletes ${joinAnd(lead)}.`, learned: [...learned, ...discussed], nothing, button: nothing ? "Delete discussion" : "Delete discussion and its learning" };
}

// api needs deletionImpact(id) and deleteDiscussion(id, confirmed). `onChange(state)` receives
// { open, discussion, impact, busy }; `onDeleted(discussion)` runs after the server deleted it; `onError(message)` otherwise.
export function createDeleteFlow(api, { onChange = () => {}, onDeleted = () => {}, onError = () => {} } = {}) {
  let state = { open: false, discussion: null, impact: null, busy: false };
  const set = (next) => { state = { ...state, ...next }; onChange(state); };
  const reset = () => set({ open: false, discussion: null, impact: null, busy: false });
  return {
    get state() { return state; },
    ask(discussion) {
      set({ open: true, discussion, impact: null, busy: false });
      api.deletionImpact(discussion.id).then(
        (impact) => { if (state.open && state.discussion.id === discussion.id) set({ impact }); },
        (failure) => { if (state.open && state.discussion.id === discussion.id) { reset(); onError(failure.message); } });
    },
    cancel() { if (!state.busy) reset(); },
    confirm() {
      if (!state.open || !state.impact || state.busy) return Promise.resolve(false);  // nothing to confirm until the owner has seen the counts
      const discussion = state.discussion;
      set({ busy: true });
      return api.deleteDiscussion(discussion.id, true).then(
        () => { reset(); onDeleted(discussion); return true; },
        (failure) => { reset(); onError(failure.message); return false; });
    },
  };
}
