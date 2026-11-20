"""M5: the safe Markdown-subset renderer (markup.js) and maths. Node runs the real file with the real vendored KaTeX.

The checks live in one Node script (the same way the other web tests work); each prints "ok" or throws.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which("node")
STATIC_DIR = Path(__file__).resolve().parents[1] / "src" / "pia" / "server" / "static"

CHECK = r"""
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { parseBlocks, renderMarkup, typeset, inlineMathEnd } from "./js/markup.js";

const require = createRequire(import.meta.url);
globalThis.katex = require("./vendor/katex/katex.cjs");

// ---- a vnode to HTML string serialiser (function components are called; innerHTML is marked so tests can see it)
const esc = (text) => String(text).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
function ser(node) {
  if (node === null || node === undefined || node === false || node === true) return "";
  if (Array.isArray(node)) return node.map(ser).join("");
  if (typeof node === "string" || typeof node === "number") return esc(node);
  const { type, props } = node;
  if (typeof type === "function") return ser(type(props));
  const attrs = Object.entries(props || {}).filter(([k, v]) => !["children", "dangerouslySetInnerHTML"].includes(k) && typeof v !== "function" && v !== null && v !== undefined)
    .map(([k, v]) => ` ${k}="${esc(v)}"`).join("");
  if (props && props.dangerouslySetInnerHTML) return `<${type}${attrs}>[[RAW:${props.dangerouslySetInnerHTML.__html}]]</${type}>`;
  if (type === "hr") return "<hr>";
  return `<${type}${attrs}>${ser(props && props.children)}</${type}>`;
}
const render = (text, options = {}) => ser(renderMarkup(text, options));
const known = new Set([1, 2, 3]);
const titles = new Map([[3, "Hawking 1975"]]);

// ---- paragraphs, emphasis, code
assert.equal(render("Hello world"), "<p>Hello world</p>");
assert.equal(render("One\n\nTwo"), "<p>One</p><p>Two</p>");
assert.equal(render("a\nb"), "<p>a\nb</p>");
assert.equal(render("**bold** and *it* and `code`"), '<p><strong>bold</strong> and <em>it</em> and <code class="icode">code</code></p>');
assert.equal(render("2 * 3 * 4"), "<p>2 * 3 * 4</p>");
assert.equal(render("**open"), "<p>**open</p>");
assert.equal(render("a\\*b\\*"), "<p>a*b*</p>");
assert.equal(render("**bold with `a*b` inside**"), '<p><strong>bold with <code class="icode">a*b</code> inside</strong></p>');
assert.equal(render("```\nlet x = 1;\n```"), '<pre class="mcode" tabIndex="0" role="region" aria-label="Code"><code>let x = 1;</code></pre>');
assert.ok(render("```js\ncode *not bold*\n```\nafter").includes("<code>code *not bold*</code></pre><p>after</p>"));

// ---- headings become a modest bold line, never h1..h6
const heading = render("# Title\n## Sub\nplain");
assert.ok(!/<h[1-6]/.test(heading));
assert.ok(heading.startsWith('<p class="mh"><strong>Title</strong></p><p class="mh"><strong>Sub</strong></p><p>plain</p>'));

// ---- lists, one nesting level
assert.equal(render("- a\n- b"), "<ul><li>a</li><li>b</li></ul>");
assert.equal(render("1. one\n2. two"), "<ol><li>one</li><li>two</li></ol>");
assert.equal(render("3. three\n4. four"), '<ol start="3"><li>three</li><li>four</li></ol>');
assert.equal(render("- a\n  - b\n  - c\n- d"), "<ul><li>a<ul><li>b</li><li>c</li></ul></li><li>d</li></ul>");
assert.equal(render("1. a\n\n2. b"), "<ol><li>a</li><li>b</li></ol>");
assert.equal(render("- a\n  more of a\n- b"), "<ul><li>a\nmore of a</li><li>b</li></ul>");
assert.equal(render("text\n- a"), "<p>text</p><ul><li>a</li></ul>");
assert.equal(render("---"), "<hr>");

// ---- hostile input stays inert text
const hostile = [
  "<script>alert(1)</script>",
  "<img src=x onerror=alert(1)>",
  "[click](javascript:alert(1))",
  "&lt;b&gt; &amp; &#60;i&#62;",
  "<a href=\"http://evil\">x</a>",
  "https://example.com/path?a=1&b=2",
  "[title](https://example.com)",
  "<iframe src=//x></iframe>",
];
for (const text of hostile) {
  const out = render(text, { known });
  assert.ok(!/<(script|img|iframe|a)\b/.test(out), text + " -> " + out);
  assert.ok(!out.includes("[[RAW"), text);
}
assert.equal(render("<script>alert(1)</script>"), "<p>&lt;script&gt;alert(1)&lt;/script&gt;</p>");
assert.equal(render("[click](javascript:alert(1))"), "<p>[click](javascript:alert(1))</p>");
assert.equal(render("https://example.com/x"), "<p>https://example.com/x</p>");
assert.equal(render("&lt;b&gt;"), "<p>&amp;lt;b&amp;gt;</p>");
assert.equal(render("[1](https://example.com)", { known }), "<p>[1](https://example.com)</p>");
assert.equal(render("```\n<script>x</script>\n```"), '<pre class="mcode" tabIndex="0" role="region" aria-label="Code"><code>&lt;script&gt;x&lt;/script&gt;</code></pre>');
// hostile maths: KaTeX never emits scripts/handlers/links with trust off; whatever happens, nothing live comes out
for (const src of ["$\\href{javascript:alert(1)}{x}$", "$\\includegraphics{x.png}$", "$\\url{http://e}$", "$$\\htmlClass{a}{b}$$", "$<script>alert(1)</script>$", "$\\text{<img src=x onerror=alert(1)>}$"]) {
  const out = render(src);
  const raw = (out.match(/\[\[RAW:(.*)\]\]/s) || [, ""])[1];
  assert.ok(!/<\s*(script|img|iframe|a)\b|\son[a-z]+=|javascript:/i.test(raw), src + " -> " + raw);
  assert.ok(!/<(script|img|iframe|a)\b/.test(out.replace(/\[\[RAW:.*\]\]/s, "")), src + " -> " + out);
}

// ---- currency vs maths
const noMath = ["It costs $5 and $10.", "Between $5 and $6, or $5.00-$6.00.", "Pay US$5 now", "a $ b $ c", "$5", "I have $5, you have $10, we have $15 total", "price: \\$5 and \\$6"];
for (const text of noMath) assert.ok(!render(text).includes("[[RAW"), text + " -> " + render(text));
assert.equal(render("price \\$5 and \\$6"), "<p>price $5 and $6</p>");
assert.equal(render("It costs $5 and $10."), "<p>It costs $5 and $10.</p>");
for (const text of ["Let $x^2$ be", "($E = mc^2$)", "so $a+b$.", "Given $\\alpha$, then", "$x$"]) assert.ok(render(text).includes("[[RAW"), text);
assert.equal(inlineMathEnd("$x$ y", 0), 2);
assert.equal(inlineMathEnd("$5 and $x$", 0), -1);
assert.ok(render("costs $5 and $x+1$ here").includes("[[RAW"));
assert.ok(render("costs $5 and $x+1$ here").startsWith("<p>costs $5 and "));
// display maths
const d1 = render("$$\nE = mc^2\n$$");
assert.ok(d1.startsWith('<div class="mathblock"') && d1.includes("[[RAW") && d1.includes("<math"), d1);
assert.ok(render("$$E = mc^2$$").includes('class="mathblock"'));
assert.ok(render("\\[ a^2 + b^2 = c^2 \\]").includes('class="mathblock"'));
assert.ok(render("so \\(a+b\\) holds").includes("[[RAW"));
assert.ok(render("text then $$a=b$$ inline display").includes('<div class="math block">'));
assert.ok(render("$$\na\n$$\ntrailing words").endsWith("<p>trailing words</p>"));
// it is MathML, with no HTML-output spans or fonts
const mathml = typeset("\\frac{a}{b}", false);
assert.ok(mathml.includes("<math") && !mathml.includes("katex-html"));

// ---- maths that cannot be typeset falls back to code
const bad = render("so $\\frac{a$ fails and $\\badcommand{x}$ too");
assert.ok(!bad.includes("[[RAW"), bad);
assert.ok(bad.includes('<code class="icode mathfail">'), bad);
const badBlock = render("$$\n\\begin{foo}\n$$");
assert.ok(badBlock.includes('<pre class="mcode mathfail"') && !badBlock.includes("[[RAW"), badBlock);
// no KaTeX loaded at all: code, not a crash
const saved = globalThis.katex; globalThis.katex = undefined;
assert.ok(render("$q^77$ here and $$y9$$").includes('<code class="icode mathfail">q^77</code>'));
globalThis.katex = saved;
// an output that looks unsafe is refused even if KaTeX produced it
globalThis.katex = { renderToString: () => '<span class="katex"><math><mi>x</mi></math><img src=x onerror=alert(1)></span>' };
assert.equal(typeset("zz1", false), null);
globalThis.katex = { renderToString: () => { throw new Error("boom"); } };
assert.equal(typeset("zz2", false), null);
globalThis.katex = saved;

// ---- streaming: partial and unclosed input renders sanely at every prefix
const reply = "Start **bold** then $x^2$ and [1].\n\n```py\nprint(1)\n```\n\n$$\nT = \\frac{\\hbar c^3}{8\\pi G M k_B}\n$$\n\n- one\n  - two\n1. [2, 3] end `c";
for (let cut = 0; cut <= reply.length; cut += 1) {
  const out = render(reply.slice(0, cut), { known });
  assert.ok(!/<(script|img|iframe)\b/.test(out.replace(/\[\[RAW:.*?\]\]/gs, "")), "prefix " + cut);
}
assert.equal(render("$$\nE = mc"), '<pre class="mcode pending" tabIndex="0" role="region" aria-label="Code"><code>$$\nE = mc</code></pre>');
assert.equal(render("```py\nprint(1"), '<pre class="mcode pending" tabIndex="0" role="region" aria-label="Code"><code>print(1</code></pre>');
assert.equal(render("an open $x + and **b"), "<p>an open $x + and **b</p>");
assert.equal(render("partial [1"), "<p>partial [1</p>");
assert.equal(render("a `open"), "<p>a `open</p>");
assert.equal(render(""), "");

// ---- citation markers
const cited = render("Hawking found it [3] and later [1, 2].", { known, titles });
assert.ok(cited.includes('<sup class="cite"><button type="button" class="citebtn" aria-label="Source 3: Hawking 1975" title="Source 3: Hawking 1975" data-source="3">3</button></sup>'), cited);
assert.ok(cited.includes('aria-label="Source 1"') && cited.includes('<span class="sep">,</span>') && cited.includes('aria-label="Source 2"'), cited);
assert.ok(render("see [9]", { known }) === "<p>see [9]</p>");                       // an unknown source stays text
assert.ok(render("see [3]") === "<p>see [3]</p>");                                  // no sources known: text
assert.ok(render("code `[3]` and $a_{[3]}$", { known }).includes("[3]") && !render("code `[3]`", { known }).includes("citebtn"));
let clicked = 0;
const nodes = renderMarkup("x [3]", { known, onCite: (n) => { clicked = n; } });
const button = nodes[0].props.children[1].props.children;       // p > [ "x ", sup > button ]
button.props.onClick();
assert.equal(clicked, 3);
// partial / unchecked markers: numbered in order across the whole reply, as the server numbers them
const verification = { partial: [[1, 2]], unchecked: [[2, 1]] };
const mixed = render("First [1]. Second [1, 2]. Third [1].", { known, verification, titles });
assert.ok(mixed.includes('aria-label="Source 2 (partly supported)"') && mixed.includes("citebtn partial"), mixed);
assert.ok(mixed.includes('<sup class="cite partial">'), mixed);
assert.ok(mixed.includes('aria-label="Source 1 (not checked)"'), mixed);
assert.equal((mixed.match(/ partial/g) || []).length, 2);                           // the sup and the one button
// markers inside code and maths still advance the count, like the server's
const counted = render("`[1]` then [1] and [2].\n\n```\n[3]\n```\n\nlast [1].", { known, verification: { partial: [[4, 1]] } });
assert.ok(/\[1\]<\/code> then .*Source 1.*citebtn".*Source 2.*/s.test(counted));
assert.ok(counted.includes("last <sup class=\"cite partial\">"), counted);

// ---- block quotes
assert.equal(render("> quoted *x*\n> more"), "<blockquote><p>quoted <em>x</em>\nmore</p></blockquote>");

// ---- a long, realistic reply parses without throwing and keeps one h-free structure
const long = "## Derivation\n\nThe temperature is\n\n$$T_H = \\frac{\\hbar c^3}{8 \\pi G M k_B}$$\n\nwhere:\n\n- $\\hbar$ is the reduced Planck constant\n- $M$ is the mass [1]\n\n1. Start\n2. Finish";
const longOut = render(long, { known, titles });
assert.ok(longOut.includes('class="mathblock"') && longOut.includes("<ul>") && longOut.includes("<ol>") && !/<h[1-6]/.test(longOut));
console.log("ok");
"""


@pytest.mark.skipif(NODE is None, reason="Node.js is not installed")
def test_markup_renders_a_safe_markdown_subset_and_maths(tmp_path):
    (tmp_path / "js").mkdir()
    (tmp_path / "vendor" / "katex").mkdir(parents=True)
    shutil.copy(STATIC_DIR / "js" / "markup.js", tmp_path / "js" / "markup.js")
    shutil.copy(STATIC_DIR / "vendor" / "preact-htm.js", tmp_path / "vendor" / "preact-htm.js")
    shutil.copy(STATIC_DIR / "vendor" / "katex" / "katex.min.js", tmp_path / "vendor" / "katex" / "katex.cjs")
    (tmp_path / "check.mjs").write_text(CHECK, encoding="utf-8")
    (tmp_path / "package.json").write_text('{"type": "module"}', encoding="utf-8")
    result = subprocess.run([NODE, "check.mjs"], cwd=tmp_path, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0 and result.stdout.strip() == "ok", result.stdout + result.stderr


def test_only_the_math_component_can_insert_markup():
    """No innerHTML or dangerouslySetInnerHTML anywhere in the web app except the one MathHtml component."""
    found: dict[str, int] = {}
    for path in (STATIC_DIR / "js").glob("*.js"):
        text = path.read_text(encoding="utf-8")
        code = re.sub(r"//[^\n]*", "", text)                 # comments may name the property
        hits = len(re.findall(r"innerHTML|outerHTML|insertAdjacentHTML|dangerouslySetInnerHTML|document\.write|\.createContextualFragment", code))
        if hits:
            found[path.name] = hits
    assert found == {"markup.js": 1}, found
    source = (STATIC_DIR / "js" / "markup.js").read_text(encoding="utf-8")
    component = re.search(r"export function MathHtml\(.*?\n}\n", source, re.S)
    assert component and "dangerouslySetInnerHTML" in component.group(0)


def test_katex_is_vendored_with_its_licence_and_loaded_without_a_cdn():
    vendor = STATIC_DIR / "vendor" / "katex"
    assert (vendor / "katex.min.js").stat().st_size > 100_000
    assert "MIT License" in (vendor / "LICENSE.txt").read_text(encoding="utf-8")
    third_party = (STATIC_DIR / "THIRD_PARTY.md").read_text(encoding="utf-8")
    assert "vendor/katex/katex.min.js" in third_party and "0.16.47" in third_party
    index = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert '<script src="/static/vendor/katex/katex.min.js" defer></script>' in index
    assert not re.search(r"https?://", index)               # nothing is loaded from another site
