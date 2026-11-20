// Model text as safe, formatted content. A small Markdown subset is parsed into Preact vnodes directly: paragraphs, lists,
// **bold**, *italic*, `code`, fenced code, headings (shown as a modest bold line), $maths$, and [n] citation markers.
//
// Safety rules (SPEC 5.12, N7):
//  - Text only ever reaches the page as text nodes. HTML in model text is just characters; links are never made (a bare URL
//    or "[title](url)" stays text, because the margin's Sources are the links).
//  - The one place a string becomes markup is the MathHtml component below: KaTeX's MathML output for a formula, produced with
//    trust off. It is checked once more before use, and a formula that fails or looks wrong is shown as code instead.
//  - No DOM is touched here (parsing and building vnodes only), so Node can test it (tests/test_discuss_m5.py).
import { h, useMemo } from "../vendor/preact-htm.js";

const ERROR_COLOR = "#b4d0b4";
const MATH_OPTIONS = { output: "mathml", throwOnError: false, trust: false, maxSize: 10, maxExpand: 200, strict: "ignore", errorColor: ERROR_COLOR };   // the colour only an unknown command is drawn in (see typeset)
const MATH_CACHE_MAX = 300;      // formulas kept so a streaming reply does not re-typeset every formula on every frame
const INLINE_MATH_MAX = 600;     // an inline $...$ longer than this is not treated as maths
const ESCAPABLE = "\\`*_$[]";
const CITATION = /\[(\d{1,3}(?:\s*,\s*\d{1,3})*)\](?!\()/y;
const CITATION_ANYWHERE = /\[(\d{1,3}(?:\s*,\s*\d{1,3})*)\]/g;   // same pattern the server numbers markers with
const DISPLAY_FENCES = [["$$", "$$"], ["\\[", "\\]"]];

// ---------------------------------------------------------------------------------------------------------------------
// Blocks

const FENCE = /^\s*(`{3,}|~{3,})\s*([\w+#.-]*)\s*$/;
const HEADING = /^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$/;
const RULE = /^\s{0,3}([-*_])(\s*\1){2,}\s*$/;
const QUOTE = /^\s{0,3}>\s?(.*)$/;
const ITEM = /^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$/;

const indentOf = (line) => line.match(/^\s*/)[0].replace(/\t/g, "    ").length;
const isBlank = (line) => line.trim() === "";
const displayOpener = (line) => DISPLAY_FENCES.find(([open]) => line.trim().startsWith(open));
const startsBlock = (line) => FENCE.test(line) || HEADING.test(line) || RULE.test(line) || QUOTE.test(line) || ITEM.test(line) || Boolean(displayOpener(line));

// Display maths opens a block when a line starts with $$ (or \[). Returns [block, nextIndex], or null when it is not one.
function displayMath(lines, at) {
  const opener = displayOpener(lines[at]);
  if (!opener) return null;
  const [open, close] = opener;
  const first = lines[at].trim().slice(open.length);
  const closeAt = first.indexOf(close);
  if (closeAt >= 0) {
    if (first.slice(closeAt + close.length).trim() !== "") return null;     // text after the formula: a paragraph with inline maths
    return [{ t: "math", src: first.slice(0, closeAt).trim() }, at + 1];
  }
  const body = [first];
  for (let next = at + 1; next < lines.length; next += 1) {
    const line = lines[next];
    const end = line.indexOf(close);
    if (end >= 0) {
      body.push(line.slice(0, end));
      const rest = line.slice(end + close.length).trim();
      const blocks = [{ t: "math", src: body.join("\n").trim() }];
      if (rest) blocks.push({ t: "p", text: rest });
      return [blocks, next + 1];
    }
    body.push(line);
  }
  // Still being written (or never closed): shown as plain preformatted text until the closing $$ arrives.
  return [{ t: "code", text: lines.slice(at).join("\n"), lang: "", open: true }, lines.length];
}

function fencedCode(lines, at) {
  const match = lines[at].match(FENCE);
  const fence = match[1];
  const body = [];
  let next = at + 1;
  for (; next < lines.length; next += 1) {
    const line = lines[next].trim();
    if (line.startsWith(fence[0].repeat(fence.length)) && line.replace(new RegExp("^\\" + fence[0] + "+"), "").trim() === "") break;
    body.push(lines[next]);
  }
  return [{ t: "code", text: body.join("\n"), lang: match[2] || "", open: next >= lines.length }, Math.min(next + 1, lines.length)];
}

// A run of list lines starting at `at`. Items nest one level (an indented item belongs to the item above it).
function list(lines, at) {
  const first = lines[at].match(ITEM);
  const base = indentOf(lines[at]);
  const ordered = /\d/.test(first[2]);
  const root = { t: ordered ? "ol" : "ul", start: ordered ? Number.parseInt(first[2], 10) : 1, items: [] };
  let parent = null;          // the top-level item a nested list belongs to
  let item = null;            // the item taking continuation lines
  let next = at;
  while (next < lines.length) {
    const line = lines[next];
    if (isBlank(line)) {
      let peek = next + 1;
      while (peek < lines.length && isBlank(lines[peek])) peek += 1;
      if (peek >= lines.length || !(ITEM.test(lines[peek]) || (indentOf(lines[peek]) >= base + 2 && !FENCE.test(lines[peek])))) break;
      next = peek;
      continue;
    }
    const match = line.match(ITEM);
    if (match) {
      const indent = indentOf(line);
      if (indent < base) break;
      if (indent >= base + 2 && parent) {
        if (!parent.children) parent.children = { t: /\d/.test(match[2]) ? "ol" : "ul", start: /\d/.test(match[2]) ? Number.parseInt(match[2], 10) : 1, items: [] };
        item = { text: match[3] };
        parent.children.items.push(item);
      } else {
        if (/\d/.test(match[2]) !== ordered) break;     // a bullet list followed by a numbered one is two lists
        item = { text: match[3], children: null };
        parent = item;
        root.items.push(item);
      }
      next += 1;
      continue;
    }
    if (FENCE.test(line) || HEADING.test(line) || displayOpener(line) || QUOTE.test(line) && indentOf(line) < base + 2) break;
    if (indentOf(line) < base + 2 && !item) break;
    item.text += "\n" + line.trim();
    next += 1;
  }
  return [root, next];
}

export function parseBlocks(source) {
  const lines = String(source || "").replace(/\r\n?/g, "\n").split("\n");
  const blocks = [];
  let at = 0;
  while (at < lines.length) {
    const line = lines[at];
    if (isBlank(line)) { at += 1; continue; }
    let made = null;
    if (FENCE.test(line)) made = fencedCode(lines, at);
    else if (displayOpener(line)) made = displayMath(lines, at);
    if (!made && HEADING.test(line)) made = [{ t: "h", text: line.match(HEADING)[1] }, at + 1];
    if (!made && RULE.test(line) && !ITEM.test(line)) made = [{ t: "hr" }, at + 1];
    if (!made && QUOTE.test(line)) {
      const inner = [];
      let next = at;
      for (; next < lines.length && QUOTE.test(lines[next]); next += 1) inner.push(lines[next].match(QUOTE)[1]);
      made = [{ t: "quote", blocks: parseBlocks(inner.join("\n")) }, next];
    }
    if (!made && ITEM.test(line)) made = list(lines, at);
    if (!made) {
      let next = at + 1;
      while (next < lines.length && !isBlank(lines[next]) && !startsBlock(lines[next])) next += 1;
      made = [{ t: "p", text: lines.slice(at, next).join("\n") }, next];
    }
    const [block, after] = made;
    if (Array.isArray(block)) blocks.push(...block); else blocks.push(block);
    at = after;
  }
  return blocks;
}

// ---------------------------------------------------------------------------------------------------------------------
// Inline text

// A ctx carries what the citation markers need: `known` (source numbers), `titles`, `verification`, `onCite`, and `counter`
// ({ n }), which numbers the markers in the order they appear in the whole reply, as the server's citation check does.
function skipCounted(ctx, text) {
  for (const match of text.matchAll(CITATION_ANYWHERE)) {
    if (match[1].split(",").every((part) => ctx.known && ctx.known.has(Number(part.trim())))) ctx.counter.n += 1;
  }
}

// The end of a `$...$` formula that opens at `at`, or -1. The rules keep currency out: the opening $ must be followed by a
// non-space and not follow a letter or digit; the closing $ must follow a non-space and not be followed by a digit. The first
// $ after the opener decides: "costs $5 and $10" has none that qualifies, so nothing is maths.
export function inlineMathEnd(src, at) {
  const after = src[at + 1];
  if (!after || /\s/.test(after) || after === "$") return -1;
  if (at > 0 && /[A-Za-z0-9]/.test(src[at - 1])) return -1;
  for (let k = at + 1; k < src.length && k - at <= INLINE_MATH_MAX; k += 1) {
    if (src[k] === "\\") { k += 1; continue; }
    if (src[k] === "\n" && src[k + 1] === "\n") return -1;
    if (src[k] !== "$") continue;
    if (/\s/.test(src[k - 1]) || /\d/.test(src[k + 1] || "")) return -1;
    return k;
  }
  return -1;
}

// The closing delimiter of bold/italic: skips code spans and escapes, needs a non-space before it.
function findClose(src, from, delim) {
  for (let k = from; k < src.length; k += 1) {
    const ch = src[k];
    if (ch === "\\") { k += 1; continue; }
    if (ch === "`") {
      let run = 1;
      while (src[k + run] === "`") run += 1;
      const end = src.indexOf("`".repeat(run), k + run);
      if (end > 0) { k = end + run - 1; continue; }
      k += run - 1;
      continue;
    }
    if (delim === "*" && ch === "*" && src[k + 1] === "*") { k += 1; continue; }
    if (src.startsWith(delim, k) && !/\s/.test(src[k - 1] || " ")) return k;
  }
  return -1;
}

function citation(numbers, ctx) {
  const index = ctx.counter.n;
  ctx.counter.n += 1;
  const states = numbers.map((number) => stateFor(ctx.verification, index, number));
  const partly = states.includes("partial");
  const buttons = [];
  numbers.forEach((number, at) => {
    if (at > 0) buttons.push(h("span", { class: "sep" }, ","));
    const title = ctx.titles && ctx.titles.get(number);
    const label = `Source ${number}${title ? ": " + title : ""}${states[at] === "partial" ? " (partly supported)" : ""}${states[at] === "unchecked" ? " (not checked)" : ""}`;
    buttons.push(h("button", { type: "button", class: "citebtn" + (states[at] === "partial" ? " partial" : ""), "aria-label": label, title: label, "data-source": number, onClick: () => ctx.onCite && ctx.onCite(number) }, String(number)));
  });
  return h("sup", { class: "cite" + (partly ? " partial" : "") }, ...buttons);
}

// "partial" or "unchecked" for one number in one marker (same meaning as citationState in sources.js).
function stateFor(verification, index, number) {
  if (!verification) return "";
  const has = (pairs) => (pairs || []).some((pair) => pair[0] === index && pair[1] === number);
  if (has(verification.partial)) return "partial";
  if (has(verification.unchecked)) return "unchecked";
  return "";
}

export function inline(src, ctx) {
  const out = [];
  let buffer = "";
  let at = 0;
  const flush = () => { if (buffer) { out.push(buffer); buffer = ""; } };
  const push = (node) => { flush(); out.push(node); };
  while (at < src.length) {
    const ch = src[at];
    if (ch === "\\") {
      const next = src[at + 1];
      if (next === "(" || next === "[") {
        const close = src.indexOf(next === "(" ? "\\)" : "\\]", at + 2);
        if (close > at + 2) {
          const body = src.slice(at + 2, close);
          skipCounted(ctx, body);
          push(h(MathView, { src: body.trim(), display: next === "[" }));
          at = close + 2;
          continue;
        }
      }
      if (next && ESCAPABLE.includes(next)) { buffer += next; at += 2; continue; }
      buffer += ch; at += 1;
      continue;
    }
    if (ch === "`") {
      let run = 1;
      while (src[at + run] === "`") run += 1;
      const end = src.indexOf("`".repeat(run), at + run);
      if (end > 0) {
        let body = src.slice(at + run, end);
        if (/^ .* $/s.test(body) && body.trim()) body = body.slice(1, -1);
        skipCounted(ctx, body);
        push(h("code", { class: "icode" }, body));
        at = end + run;
      } else { buffer += "`".repeat(run); at += run; }
      continue;
    }
    if (ch === "$") {
      if (src[at + 1] === "$") {
        const close = src.indexOf("$$", at + 2);
        if (close > at + 2) {
          const body = src.slice(at + 2, close);
          skipCounted(ctx, body);
          push(h(MathView, { src: body.trim(), display: true }));
          at = close + 2;
        } else { buffer += "$$"; at += 2; }
        continue;
      }
      const end = inlineMathEnd(src, at);
      if (end > 0) {
        const body = src.slice(at + 1, end);
        skipCounted(ctx, body);
        push(h(MathView, { src: body, display: false }));
        at = end + 1;
        continue;
      }
      buffer += ch; at += 1;
      continue;
    }
    if (ch === "*") {
      const bold = src[at + 1] === "*";
      const delim = bold ? "**" : "*";
      const start = at + delim.length;
      if (start < src.length && !/\s/.test(src[start]) && (bold || src[start] !== "*")) {
        const close = findClose(src, start, delim);
        if (close > start) {
          push(h(bold ? "strong" : "em", null, ...inline(src.slice(start, close), ctx)));
          at = close + delim.length;
          continue;
        }
      }
      buffer += delim; at += delim.length;
      continue;
    }
    if (ch === "[") {
      CITATION.lastIndex = at;
      const match = CITATION.exec(src);
      if (match) {
        const numbers = match[1].split(",").map((part) => Number(part.trim()));
        if (ctx.known && numbers.every((number) => ctx.known.has(number))) {
          push(citation(numbers, ctx));
          at += match[0].length;
          continue;
        }
      }
    }
    buffer += ch; at += 1;
  }
  flush();
  return out;
}

// ---------------------------------------------------------------------------------------------------------------------
// Maths

const mathCache = new Map();
const looksSafe = (markup) => !/<\s*(script|iframe|object|embed|style|link|img|svg|a)\b|\son[a-z]+\s*=|javascript:/i.test(markup);

// KaTeX's MathML for a formula as a string, or null when it cannot be typeset (not loaded, a parse error, or an output that
// does not look like plain MathML). A null means the caller shows the formula as code.
export function typeset(src, display) {
  const key = (display ? "d:" : "i:") + src;
  if (mathCache.has(key)) return mathCache.get(key);
  let result = null;
  const katex = globalThis.katex;
  if (katex && typeof katex.renderToString === "function" && src.trim()) {
    try {
      const out = katex.renderToString(src, { ...MATH_OPTIONS, displayMode: display });
      if (typeof out === "string" && !out.includes("katex-error") && !out.includes(ERROR_COLOR) && out.includes("<math") && looksSafe(out)) result = out;
    } catch (error) {
      result = null;
    }
  }
  if (mathCache.size >= MATH_CACHE_MAX) mathCache.clear();
  mathCache.set(key, result);
  return result;
}

// The ONLY place in the web app where a string becomes markup (see the guard in tests/test_discuss_m5.py).
export function MathHtml({ markup, display }) {
  return h(display ? "div" : "span", { class: display ? "math block" : "math", dangerouslySetInnerHTML: { __html: markup } });
}

// A formula: typeset when possible, otherwise its source as code (never an error message, never raw HTML).
export function MathView({ src, display }) {
  const markup = typeset(src, display);
  if (markup) return h(MathHtml, { markup, display });
  return display
    ? h("pre", { class: "mcode mathfail", tabIndex: 0, role: "region", "aria-label": "Formula (as written)" }, h("code", null, src))
    : h("code", { class: "icode mathfail" }, src);
}

// ---------------------------------------------------------------------------------------------------------------------
// Rendering

function renderList(node, ctx) {
  const tag = node.t;
  const props = tag === "ol" && node.start !== 1 ? { start: node.start } : null;
  return h(tag, props, ...node.items.map((entry) => h("li", null, ...inline(entry.text, ctx), entry.children ? renderList(entry.children, ctx) : null)));
}

export function renderBlock(block, ctx) {
  switch (block.t) {
    case "p": return h("p", null, ...inline(block.text, ctx));
    case "h": return h("p", { class: "mh" }, h("strong", null, ...inline(block.text, ctx)));
    case "code":
      skipCounted(ctx, block.text);
      return h("pre", { class: "mcode" + (block.open ? " pending" : ""), tabIndex: 0, role: "region", "aria-label": "Code" }, h("code", null, block.text));
    case "math": return h("div", { class: "mathblock", tabIndex: 0, role: "group", "aria-label": "Equation" }, h(MathView, { src: block.src, display: true }));
    case "ul":
    case "ol": return renderList(block, ctx);
    case "quote": return h("blockquote", null, ...block.blocks.map((inner) => renderBlock(inner, ctx)));
    case "hr": return h("hr", null);
    default: return null;
  }
}

export function renderMarkup(text, options = {}) {
  const ctx = { known: options.known, titles: options.titles, verification: options.verification, onCite: options.onCite, counter: { n: 0 } };
  return parseBlocks(text).map((block) => renderBlock(block, ctx));
}

// A model's reply. Re-parsed only when something it depends on changes, so a long page does not re-typeset on every frame
// of a stream that is writing the last message.
export function Markup({ text, known, titles, verification, onCite }) {
  return useMemo(() => renderMarkup(text, { known, titles, verification, onCite }), [text, known, titles, verification, onCite]);
}
