// Pure helpers for Interests > Learning: no DOM, no network (tested with Node).

export const GROUP_KIND = { understood: "understood", discussed: "discussed", asked: "asked", corrected: "misconception", connections: "connected" };

export function shortDate(stamp) {
  const date = new Date(stamp);
  return Number.isNaN(date.getTime()) ? "" : date.toLocaleDateString("en-GB", { day: "numeric", month: "short" });
}

// Which concepts a group shows (the same rule as the server's counts).
export function inGroup(concept, key) {
  if (key === "understood") return concept.level === "understood";
  if (key === "met") return ["encountered", "read", "noted"].includes(concept.level);
  return concept.kinds.includes(GROUP_KIND[key]);
}

// The one piece of evidence a group's row quotes: the newest event of the group's own kind (or the deciding one).
export function leadEvidence(concept, key) {
  const wanted = GROUP_KIND[key];
  return concept.events.find((event) => event.kind === wanted) || concept.events.find((event) => event.discussion_id) || concept.events[0] || null;
}

export function minutesText(seconds) {
  const minutes = Math.round((seconds || 0) / 60);
  return minutes <= 1 ? "Read for about a minute" : `Read for ${minutes} min`;
}

