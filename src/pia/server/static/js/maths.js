// Maths in a discovery: LaTeX to MathML with the vendored Temml, drawn with DOM calls only (never a markup string) under the page's
// strict CSP. Temml is loaded the first time a discovery has a formula and never otherwise. If it cannot be loaded, throws,
// or the browser reports a CSP violation while drawing, the LaTeX source is shown in monospace instead.
import { mathOutcome } from "./curiosity-util.js";

const BASE = "/static/vendor/temml/";
let loading = null;

function load() {
  if (loading) return loading;
  loading = new Promise((resolve, reject) => {
    const link = document.createElement("link");
    link.rel = "stylesheet";
    link.href = BASE + "Temml-Local.css";
    document.head.append(link);
    const script = document.createElement("script");
    script.src = BASE + "temml.min.js";
    script.onload = () => (window.temml ? resolve(window.temml) : reject(new Error("Temml did not load")));
    script.onerror = () => reject(new Error("Temml could not be loaded"));
    document.head.append(script);
  });
  loading.catch(() => { loading = null; });
  return loading;
}

const LIMITS = { trust: false, maxSize: 20, maxExpand: 200, throwOnError: true, displayMode: true };

// Draw `latex` into `container`. Resolves to { ok, source }.
export async function renderMath(container, latex) {
  const fallback = () => {
    container.replaceChildren();
    const code = document.createElement("code");
    code.className = "tex-source";
    code.textContent = latex;
    container.append(code);
  };
  let temml;
  try {
    temml = await load();
  } catch {
    fallback();
    return { ok: false, source: latex, reason: "unavailable" };
  }
  let violated = false;
  const onViolation = () => { violated = true; };
  document.addEventListener("securitypolicyviolation", onViolation);
  const holder = document.createElement("span");
  const outcome = mathOutcome((tex) => temml.render(tex, holder, LIMITS), latex);
  await new Promise((done) => setTimeout(done, 0));  // violation events are queued, not synchronous
  document.removeEventListener("securitypolicyviolation", onViolation);
  if (!outcome.ok || violated || !holder.querySelector("math")) {
    fallback();
    return { ok: false, source: latex, reason: outcome.reason || "csp" };
  }
  holder.querySelector("math").setAttribute("alttext", latex);
  container.replaceChildren(holder);
  return { ok: true, source: latex };
}
