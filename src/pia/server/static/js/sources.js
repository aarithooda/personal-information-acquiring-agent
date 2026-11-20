// Wording and parsing for sources and citations in a discussion. No DOM and no network, so Node can test it
// (tests/test_discuss_m3_web.py). Everything here returns plain data; discuss.js renders it as text nodes.

const KIND_LABELS = {
  library: "Your library", arxiv: "Paper · arXiv", openalex: "Paper", semantic_scholar: "Paper", wikipedia: "Encyclopedia", web: "Web page",
};
const ADAPTER_NAMES = { library: "your library", arxiv: "arXiv", openalex: "OpenAlex", semantic_scholar: "Semantic Scholar", wikipedia: "Wikipedia", web: "the web" };

export function sourceKindLabel(source) {
  return KIND_LABELS[source.kind] || "Source";
}

export function sourceYear(source) {
  const year = String(source.published || "").slice(0, 4);
  return /^\d{4}$/.test(year) ? year : "";
}

// "Hawking · Nature · 1975": authors, then where it is from, then the year. A library item has no authors, so it shows its site.
export function sourceByline(source) {
  return [source.authors, source.venue, sourceYear(source)].filter(Boolean).join(" · ");
}

export function adapterName(adapter) {
  return ADAPTER_NAMES[adapter] || adapter;
}

// ["arxiv", "openalex"] -> "arXiv and OpenAlex"; the order the server asked them in.
export function joinNames(names) {
  if (names.length <= 1) return names[0] || "";
  return names.slice(0, -1).join(", ") + " and " + names[names.length - 1];
}

// The collapsed search line under a reply: "Searched your library, arXiv and OpenAlex · 7 results".
// A source that was skipped for today's limit is not "searched": the line says so instead ("the web could not be checked today").
export function searchSummary(searched) {
  if (!Array.isArray(searched) || searched.length === 0) return "";
  const capped = searched.some((entry) => entry.capped);
  const names = [...new Set(searched.filter((entry) => !entry.capped).map((entry) => adapterName(entry.adapter)))];
  const found = searched.reduce((total, entry) => total + (entry.count || 0), 0);
  const note = capped ? "The web could not be checked today" : "";
  if (names.length === 0) return note;
  return `Searched ${joinNames(names)} · ${found === 1 ? "1 result" : `${found} results`}${note ? ` · ${note}` : ""}`;
}

// One line per query and adapter for the expanded search line; an error is written in plain words, never as a code.
export function searchLines(searched) {
  if (!Array.isArray(searched)) return [];
  return searched.map((entry) => {
    const name = adapterName(entry.adapter);
    const label = name.charAt(0).toUpperCase() + name.slice(1);
    const query = entry.query ? `“${entry.query}”` : "";
    if (entry.error) return { key: `${entry.adapter}|${entry.query}`, adapter: label, query, result: `${name} ${entry.error}`, failed: true };
    return { key: `${entry.adapter}|${entry.query}`, adapter: label, query, result: entry.count === 1 ? "1 result" : `${entry.count || 0} results`, failed: false };
  });
}

// Replies cite sources as [3] or [3, 4]. Returns parts: { text } or { cite: [3, 4] }. A marker is a citation only if every
// number in it is a source the discussion has (the server already removed the others from saved replies; a streaming
// reply is shown before that cleaning, so unknown numbers stay plain text for the moment).
export function splitCitations(text, known) {
  return numberCitations(text, known, 0).map(({ index, ...part }) => part);
}

// The same split, with each marker numbered from `first` in the order it appears in the whole reply (the server numbers the
// markers of the saved text the same way, which is how the page knows which one is only partly supported).
export function numberCitations(text, known, first = 0) {
  const parts = [];
  let counted = first;
  const pattern = /\[(\d{1,3}(?:\s*,\s*\d{1,3})*)\]/g;
  let last = 0;
  for (let match = pattern.exec(text); match; match = pattern.exec(text)) {
    const numbers = match[1].split(",").map((part) => Number(part.trim()));
    if (!numbers.every((number) => known.has(number))) continue;
    if (match.index > last) parts.push({ text: text.slice(last, match.index) });
    parts.push({ cite: numbers, index: counted });
    counted += 1;
    last = match.index + match[0].length;
  }
  if (last < text.length) parts.push({ text: text.slice(last) });
  return parts;
}

// How many markers each paragraph of a reply holds before it, so a paragraph can number its own markers from the right place.
export function markerOffsets(paragraphs, known) {
  let total = 0;
  return paragraphs.map((text) => {
    const first = total;
    total += numberCitations(text, known, 0).filter((part) => part.cite).length;
    return first;
  });
}

// "partial" or "unchecked" for one number in one marker, from the reply's `verification`; "" when it is fine (or nothing was checked).
export function citationState(verification, index, number) {
  if (!verification) return "";
  const has = (pairs) => (pairs || []).some((pair) => pair[0] === index && pair[1] === number);
  if (has(verification.partial)) return "partial";
  if (has(verification.unchecked)) return "unchecked";
  return "";
}

// One line under a reply about its citation check, or "" when there is nothing to say.
export function verificationNote(message) {
  const check = message.verification;
  if (!check || !Array.isArray(message.cited) || (message.cited.length === 0 && !check.removed)) return "";
  const notes = [];
  if (check.removed) notes.push(check.removed === 1 ? "1 citation was removed because its source did not support the sentence" : `${check.removed} citations were removed because their sources did not support the sentences`);
  if (!check.checked && message.cited.length) notes.push("Citations were not checked against their sources");
  return notes.join(" · ");
}

// New sources from a `sources` event join the list by id; the list stays in ordinal order.
export function mergeSources(current, incoming) {
  const byId = new Map(current.map((source) => [source.id, source]));
  for (const source of incoming || []) byId.set(source.id, { ...byId.get(source.id), ...source });
  return [...byId.values()].sort((a, b) => a.ordinal - b.ordinal);
}
