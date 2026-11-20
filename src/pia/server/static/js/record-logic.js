// The learning record (SPEC 5.9, 6.4): wording and Markdown for "Copy as Markdown". No DOM, no network, so Node can test it
// (tests/test_discuss_m9_web.py). The record's text is data from a model: it is only ever placed in Markdown text or text nodes here.

export const SECTIONS = [
  ["key_concepts", "Key concepts"], ["explanations", "Important explanations"], ["conclusions", "Conclusions"],
  ["open_questions", "Open questions"], ["related_topics", "Related topics"], ["next_steps", "Next steps"],
];

// A line of model text kept on one Markdown line: runs of whitespace (and any newline) become one space.
const flat = (text) => String(text || "").split(/\s+/).filter(Boolean).join(" ");

// A line that would start a heading, list or quote when it begins a Markdown line gets a backslash first (model text must not restructure the notes).
const lead = (text) => flat(text).replace(/^([#>+*-]|\d+[.)])/, "\\$1");

// A next step's source as Markdown: "[Title](url)" when it has an address, otherwise the plain title; "" when the number is not a source of this discussion.
export function sourceMarkdown(number, sources) {
  const source = (sources || []).find((entry) => entry.ordinal === number);
  if (!source) return "";
  const title = flat(source.title).replace(/[[\]]/g, "");
  return source.url && /^https?:\/\//i.test(source.url) ? `[${title}](${source.url})` : title;
}

// The record as Markdown, ready to paste into notes. `dateLabel` is the already-formatted creation date (passed in to keep this pure).
// Empty sections are left out. Sources named by a next step are written out in full rather than as [n].
export function recordMarkdown(record, sources, { dateLabel = "", anchorTitle = "" } = {}) {
  const out = [`# ${flat(record.title) || "Learning record"}`, ""];
  const meta = [dateLabel && `Learning record, ${dateLabel}`, anchorTitle && `started from "${flat(anchorTitle)}"`].filter(Boolean).join(", ");
  if (meta) out.push(`*${meta}*`, "");
  const section = (title, lines, loose) => {
    if (!lines.length) return;
    out.push(`## ${title}`, "");
    out.push(...lines.flatMap((line, index) => (loose && index ? ["", line] : [line])));
    out.push("");
  };
  section("Key concepts", (record.key_concepts || []).map((c) => `- **${flat(c.name)}**: ${flat(c.explanation)}`));
  section("Important explanations", (record.explanations || []).map((e) => `**${flat(e.question)}**\n${lead(e.answer)}`), true);
  section("Conclusions", (record.conclusions || []).map((line) => `- ${flat(line)}`));
  section("Open questions", (record.open_questions || []).map((line) => `- ${flat(line)}`));
  section("Related topics", (record.related_topics || []).map((line) => `- ${flat(line)}`));
  section("Next steps", (record.next_steps || []).map((step) => {
    const source = step.source === null || step.source === undefined ? "" : sourceMarkdown(step.source, sources);
    return `- ${flat(step.text)}${source ? ` (${source})` : ""}`;
  }));
  while (out[out.length - 1] === "") out.pop();
  return out.join("\n") + "\n";
}

// What the record's footer says about its age.
export function staleNote(record) {
  return record.stale ? "The conversation has moved on since this was written. Regenerate it to include the newer messages." : "";
}

// The margin action's label for each state.
export function recordActionLabel({ writing, has }) {
  if (writing) return "Writing the record…";
  return has ? "Go to the learning record" : "Make a learning record";
}

// A record can be made once PIA has answered at least once; never while a reply is being written.
export function canMakeRecord(messages, busy) {
  if (busy) return false;
  const saved = (messages || []).filter((m) => !String(m.id).startsWith("tmp-") && !String(m.id).startsWith("local-") && m.status !== "failed" && m.content);
  return saved.some((m) => m.role === "owner") && saved.some((m) => m.role === "assistant");
}
