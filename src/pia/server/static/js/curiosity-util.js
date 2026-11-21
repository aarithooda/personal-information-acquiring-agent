// Curiosity's pure presentation rules: no DOM, no network. Unit-tested with Node (tests/test_curiosity_web.py).
import { safeUrl } from "./util.js";

export const DIMENSION_NAMES = { familiar: "Familiar ground", adjacent: "Next door", unexpected: "Far afield" };
export const ANGLE_LABELS = { story: "Story", idea: "Idea", puzzle: "Puzzle", phenomenon: "Phenomenon", experiment: "Experiment", invention: "Invention", person: "Person", debate: "Debate" };
export const LEVEL_NAMES = { 1: "Anyone", 2: "General reader", 3: "Curious undergraduate", 4: "Advanced", 5: "Specialist" };
export const STATUS_LABELS = { established: "Established", interpretation: "Interpretation", hypothesis: "Hypothesis", speculation: "Speculation" };
export const STATUS_HINTS = {
  interpretation: "The significance or meaning the source attributes, or an illustration. PIA adds no opinion of its own.",
  hypothesis: "Proposed or likely, but not settled, in the source's own words.",
  speculation: "Conjecture, or an open question without evidence.",
};
export const INTEREST_OPTIONS = [["very", "Very interesting"], ["interesting", "Interesting"], ["neutral", "Neutral"], ["not", "Not interesting"], ["knew", "Already knew this"]];
export const DIFFICULTY_OPTIONS = [["easy", "Too easy"], ["right", "About right"], ["hard", "Too advanced"]];
export const EXPLORATION_OPTIONS = [{ value: "comfort", label: "Comfort" }, { value: "balanced", label: "Balanced" }, { value: "adventurous", label: "Adventurous" }];
export const REPORT_REASONS = [["inaccurate", "It is inaccurate"], ["confusing", "It is confusing"], ["bad_sources", "The sources are poor"], ["not_appropriate", "It is not appropriate"]];
export const FIELD_STATE_LABELS = { established: "Established", emerging: "Emerging", exploring: "Exploring", muted: "Muted" };

export function minutesText(minutes) {
  const n = Math.max(1, Math.round(minutes || 1));
  return `${n} min`;
}

// "Mathematics · Puzzle · Level 3 · 6 min": the line above a card's title and a discovery's headline.
export function cardEyebrow(item, fieldName) {
  return [fieldName || item.field_name || item.field, ANGLE_LABELS[item.angle] || "", `Level ${item.level}`, minutesText(item.minutes)].filter(Boolean).join("  ·  ");
}

export function plainCount(n, one, many = one + "s") {
  return `${n} ${n === 1 ? one : many}`;
}

// "8 discoveries · 3 close to home, 3 next door, 2 far afield"
export function setSummary(view) {
  if (!view) return "";
  const mix = view.mix || {};
  const parts = [];
  if (mix.familiar) parts.push(`${mix.familiar} close to home`);
  if (mix.adjacent) parts.push(`${mix.adjacent} next door`);
  if (mix.unexpected) parts.push(`${mix.unexpected} far afield`);
  const total = view.cards ? view.cards.length : 0;
  return [plainCount(total, "discovery", "discoveries"), parts.join(", ")].filter(Boolean).join("  ·  ");
}

// The margin note is plain text with titles in curly quotes; the page sets those in italics. Returns [{text, em}].
export function marginNoteParts(why) {
  const parts = [];
  const pattern = /“([^”]+)”/g;
  let last = 0;
  let match;
  while ((match = pattern.exec(why || "")) !== null) {
    if (match.index > last) parts.push({ text: why.slice(last, match.index), em: false });
    parts.push({ text: match[1], em: true });
    last = pattern.lastIndex;
  }
  if (last < (why || "").length) parts.push({ text: why.slice(last), em: false });
  return parts;
}

// Unmarked text is established. Anything else carries a label, and the label names its sources.
export function epistemicLabel(block) {
  if (!block || block.status === "established" || !STATUS_LABELS[block.status]) return null;
  return { label: STATUS_LABELS[block.status], hint: STATUS_HINTS[block.status] || "", refs: (block.refs || []).join(", ") };
}

export function sourceTypeLabel(source) {
  if (source.role === "library" || source.kind === "pia_item") return "From your library";
  return { paper: "Paper", book: "Book", article: "Article", web: "Web page", encyclopedia: "Encyclopedia" }[source.kind] || "Source";
}

// Only http(s) links are ever clickable. The server gives a DOI source its resolver link as `url`; an ISBN is shown as text.
export function sourceHref(source) {
  return safeUrl(source.url);
}

export function sourceLine(source) {
  return [source.publisher, source.year, source.doi ? `doi:${source.doi}` : "", source.isbn ? `ISBN ${source.isbn}` : ""].filter(Boolean).join("  ·  ");
}

export function verificationNote(v) {
  if (!v || !v.checked) return "";
  const removed = v.dropped ? `; ${v.dropped} removed` : "";
  return `${plainCount(v.checked, "statement")} checked against the sources${removed}.`;
}

// What the foot of a set says: the end, what is left today, and honesty about a thin pool.
export function endOfSet(state) {
  const { setsLeft, partial, preparing, pool } = state;
  const lines = ["That was this set."];
  if (partial) lines.push(preparing ? `PIA is preparing more discoveries${pool && (pool.screened || pool.candidates) ? ` (${(pool.screened || 0) + (pool.candidates || 0)} in progress)` : ""}.` : "This set is shorter than eight: there are not enough good discoveries ready yet.");
  const action = setsLeft > 0 ? { kind: "new", label: "New set", note: `${plainCount(setsLeft, "set")} left today` } : { kind: "done", label: "", note: "That's today's sets. Come back tomorrow." };
  return { lines, action };
}

export function toggleChoice(current, chosen) {
  return current === chosen ? null : chosen;
}

// ---------- reading time on the page (section 9.2) ----------
// Counts ACTIVE seconds only: the tab visible and focused, with input in the last `idle` seconds. One tick a second.
export class DwellTracker {
  constructor({ idle = 30, maxTick = 2 } = {}) {
    this.idleMs = idle * 1000;
    this.maxTickMs = maxTick * 1000;
    this.seconds = 0;
    this.lastTick = null;
    this.lastActivity = null;
    this.deepest = 0;
  }

  start(nowMs) {
    this.lastTick = nowMs;
    this.lastActivity = nowMs;
  }

  activity(nowMs) {
    this.lastActivity = nowMs;
  }

  tick(nowMs, visible, focused) {
    if (this.lastTick === null) this.start(nowMs);
    const elapsed = Math.min(nowMs - this.lastTick, this.maxTickMs);
    if (visible && focused && nowMs - this.lastActivity <= this.idleMs && elapsed > 0) this.seconds += elapsed / 1000;
    this.lastTick = nowMs;
  }

  reached(index) {
    this.deepest = Math.max(this.deepest, index + 1);
  }

  // The payload for one dwell event, or null when there is nothing to report. Sections reached are kept; seconds are consumed.
  take(totalSections) {
    const seconds = Math.round(this.seconds);
    if (seconds < 1) return null;
    this.seconds = 0;
    return { kind: "dwell", value: seconds, ref: `sections=${Math.min(this.deepest, totalSections)}/${Math.max(1, totalSections)}` };
  }
}

// ---------- maths ----------
// `render(latex)` is Temml's DOM renderer wrapped by the page; it throws on anything it will not draw. A throw, or a CSP
// violation reported while rendering, falls back to the LaTeX source in monospace (nothing is ever dropped silently).
export function mathOutcome(render, latex) {
  try {
    render(latex);
    return { ok: true, source: latex };
  } catch (error) {
    return { ok: false, source: latex, reason: String((error && error.message) || error).slice(0, 80) };
  }
}

// ---------- the Interests tab ----------

export function fieldBar(field) {
  const mean = Math.max(0, Math.min(1, field.mean));
  const spread = Math.min(0.5, field.uncertainty || 0);
  return { mean: Math.round(mean * 100), low: Math.round(Math.max(0, mean - spread) * 100), high: Math.round(Math.min(1, mean + spread) * 100) };
}

export function fieldCaption(field) {
  const evidence = field.evidence >= 0.5 ? `${field.evidence.toFixed(1)} of evidence` : "no evidence yet";
  return `${FIELD_STATE_LABELS[field.state] || field.state}  ·  level ${field.level}  ·  ${evidence}`;
}

export function sortFields(fields) {
  const rank = { emerging: 0, established: 1, exploring: 2, muted: 3 };
  return [...fields].sort((a, b) => (rank[a.state] - rank[b.state]) || b.mean - a.mean || a.name.localeCompare(b.name));
}
