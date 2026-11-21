// PIA Curiosity: the set page, earlier sets and the discovery page. Text from Wikipedia and the model is only ever rendered as
// text nodes; links are made only from http(s) URLs the server vetted; maths is drawn with DOM calls (maths.js).
import { html, useCallback, useEffect, useRef, useState } from "../vendor/preact-htm.js";
import { api } from "./api.js";
import {
  FIELD_STATE_LABELS, fieldBar, fieldCaption, sortFields,
  ANGLE_LABELS, DIFFICULTY_OPTIONS, DIMENSION_NAMES, DwellTracker, EXPLORATION_OPTIONS, INTEREST_OPTIONS, LEVEL_NAMES, REPORT_REASONS, cardEyebrow, endOfSet, epistemicLabel, marginNoteParts, minutesText,
  setSummary, sourceHref, sourceLine, sourceTypeLabel, toggleChoice, verificationNote,
} from "./curiosity-util.js";
import { renderMath } from "./maths.js";
import { Empty, ErrorNote, Icon, IconButton, InlineConfirm, Segmented, Skeleton, go, toast, useLoad } from "./ui.js";
import { buildRoute, safeUrl, timeAgo } from "./util.js";

const discoveryHref = (id) => buildRoute(["curiosity", "d", String(id)]);
const FIRST_SET_POLL_SECONDS = 10;
const FIRST_SET_POLL_LIMIT = 180;
const EXPLORE_PHASES = [[0, "Reading Wikipedia…"], [8, "Writing the explanation…"], [40, "Checking it against the sources…"]];

function MarginLine({ why }) {
  const parts = marginNoteParts(why);
  if (!parts.length) return null;
  return html`<p class="note cur-note">${parts.map((part) => (part.em ? html`<em>“${part.text}”</em>` : part.text))}</p>`;
}

// ---------- the set page ----------

function Card({ card, fieldName, cursor, onQuick, onSave }) {
  const quick = card.interest === "not" ? "not" : card.interest === "knew" ? "knew" : "";
  return html`<li class=${"cur-card" + (card.opened ? " opened" : "") + (quick ? " " + quick : "") + (cursor ? " cursor" : "")} data-id=${card.id}>
    <article class="body" aria-labelledby=${"cd-" + card.id}>
      <div class="meta"><span class="kind">${DIMENSION_NAMES[card.dimension] || ""}</span><span>${cardEyebrow(card, fieldName)}</span>${card.opened && html`<span class="seen">Opened</span>`}</div>
      <h2 id=${"cd-" + card.id}><a href=${discoveryHref(card.id)}>${card.title}</a></h2>
      <p class="hook">${card.hook}</p>
      <div class="acts keep">
        ${quick
          ? html`<span class="said">${quick === "not" ? "Marked not for me." : "Marked already known."}</span><button class="btn small quiet" onClick=${() => onQuick(card, null)}>Undo</button>`
          : html`<button class="btn small quiet" onClick=${() => onQuick(card, "not")}>Not for me</button><button class="btn small quiet" onClick=${() => onQuick(card, "knew")}>Knew this</button>`}
        <button class=${"icon-btn" + (card.saved ? " on" : "")} title=${card.saved ? "Remove from Library" : "Save to Library"} aria-label=${card.saved ? "Remove from Library" : "Save to Library"}
          aria-pressed=${card.saved} onClick=${() => onSave(card)}><${Icon} name="bookmark" fill=${card.saved} size=${17} /></button>
      </div>
    </article>
    <${MarginLine} why=${card.why} />
  </li>`;
}

export function Curiosity({ boot, refreshBoot, route }) {
  const state = useLoad(() => api.curiosity(), []);
  const data = state.data;
  const [waited, setWaited] = useState(0);
  const [busy, setBusy] = useState(false);
  const [names, setNames] = useState({});
  const [cursor, setCursor] = useState(-1);
  const impressed = useRef(new Set());

  useEffect(() => { api.curiosityProfile().then((profile) => setNames(Object.fromEntries(profile.fields.map((field) => [field.slug, field.name]))), () => {}); }, []);

  // First use: PIA is preparing the first set. Look again every ten seconds, for up to three minutes.
  const preparing = Boolean(data && !data.set && data.enabled && data.can_generate);
  useEffect(() => {
    if (!preparing || waited >= FIRST_SET_POLL_LIMIT) return undefined;
    const timer = setTimeout(() => { setWaited((seconds) => seconds + FIRST_SET_POLL_SECONDS); state.reload(); }, FIRST_SET_POLL_SECONDS * 1000);
    return () => clearTimeout(timer);
  }, [preparing, waited]);

  const cards = data && data.set ? data.set.cards : [];
  const patchCard = useCallback((id, change) => state.patch((current) => current && current.set && ({ ...current, set: { ...current.set, cards: current.set.cards.map((card) => (card.id === id ? { ...card, ...change } : card)) } })), [state.patch]);

  // An impression: the set was on screen for a few seconds and this card was never opened. One per discovery.
  useEffect(() => {
    if (!cards.length) return undefined;
    const timer = setTimeout(() => {
      for (const card of cards) {
        if (card.opened || card.interest || impressed.current.has(card.id)) continue;
        impressed.current.add(card.id);
        api.curiosityEvent(card.id, { kind: "impression" }).catch(() => {});
      }
    }, 4000);
    return () => clearTimeout(timer);
  }, [cards.map((card) => card.id).join()]);

  const quick = async (card, interest) => {
    const before = card.interest ?? null;
    patchCard(card.id, { interest });
    try {
      await api.curiosityFeedback(card.id, { interest });
      if (interest === "not") toast("Noted. PIA will show less like this.", { undo: () => quick({ ...card, interest: "not" }, before === "not" ? null : before) });
      else if (interest === "knew") toast("Noted. PIA will aim a little higher.", { undo: () => quick({ ...card, interest: "knew" }, before === "knew" ? null : before) });
    } catch (failure) {
      patchCard(card.id, { interest: before });
      toast(failure.message, { error: true });
    }
  };
  const save = async (card) => {
    patchCard(card.id, { saved: !card.saved });
    try {
      if (card.saved) await api.curiosityUnsave(card.id); else await api.curiositySave(card.id);
      refreshBoot();
      toast(card.saved ? "Removed from Library" : "Saved to Library");
    } catch (failure) {
      patchCard(card.id, { saved: card.saved });
      toast(failure.message, { error: true });
    }
  };

  const stateRef = useRef({});
  stateRef.current = { cards, cursor };
  useEffect(() => {
    const onKey = (event) => {
      if (document.body.dataset.overlay || event.metaKey || event.ctrlKey || event.altKey || /INPUT|TEXTAREA|SELECT/.test(event.target.tagName)) return;
      const { cards: list, cursor: at } = stateRef.current;
      if (event.key === "j") setCursor(Math.min(list.length - 1, at + 1));
      else if (event.key === "k") setCursor(Math.max(0, at - 1));
      else if (!list[at]) return;
      else if (event.key === "o" || event.key === "Enter") go(["curiosity", "d", String(list[at].id)]);
      else if (event.key === "s") save(list[at]);
      else return;
      event.preventDefault();
    };
    addEventListener("keydown", onKey);
    return () => removeEventListener("keydown", onKey);
  }, []);
  useEffect(() => { if (cursor >= 0) document.querySelector(".cur-card.cursor")?.scrollIntoView({ block: "nearest" }); }, [cursor]);

  const newSet = async () => {
    setBusy(true);
    try {
      const result = await api.curiosityNewSet();
      if (!result.set) toast("PIA has no new discoveries ready yet. It is preparing more.");
      setCursor(-1);
      state.reload();
    } catch (failure) {
      toast(failure.message, { error: true });
      state.reload();
    } finally {
      setBusy(false);
    }
  };
  const setting = async (change) => {
    try {
      await api.curiositySettings(change);
      state.reload();
      refreshBoot();
    } catch (failure) {
      toast(failure.message, { error: true });
    }
  };

  const end = data && data.set ? endOfSet({ setsLeft: data.sets_left, partial: data.set.partial, preparing: data.preparing, pool: data.pool }) : null;

  return html`<div class="page cur-page">
    <header class="page-head"><h1>Curiosity</h1>
      ${data && data.set
        ? html`<p class="standfirst">${setSummary(data.set)}</p>`
        : html`<p class="standfirst">One idea at a time, chosen to widen what you know. A set is eight discoveries and it ends.</p>`}
      ${data && html`<div class="cur-controls"><${Segmented} label="How adventurous" value=${data.settings.exploration} options=${EXPLORATION_OPTIONS} onChange=${(value) => setting({ exploration: value })} />
        ${data.has_earlier && html`<a class="textlink" href="#/curiosity/sets">Earlier sets</a>`}</div>`}
    </header>
    ${state.loading && !data && html`<${Skeleton} rows=${4} />`}
    ${state.error && html`<${ErrorNote} message=${state.error} retry=${state.reload} />`}
    ${data && !data.enabled && html`<div class="callout cur-off"><b>Curiosity is switched off.</b> While it is off PIA writes no new discoveries and makes no model calls for it.
      ${data.set ? " Your current set is still here." : ""} <button class="btn small primary" onClick=${() => setting({ enabled: true })}>Turn on Curiosity</button></div>`}
    ${data && data.enabled && !data.can_generate && html`<div class="callout">No model key is configured, so PIA cannot write new discoveries. Anything already written still appears here. Add GROQ_API_KEY to enable it.</div>`}
    ${data && !data.set && html`<${Empty} title=${preparing ? "Preparing your first set…" : "No discoveries yet"}>
      ${preparing
        ? (waited >= FIRST_SET_POLL_LIMIT ? "This is taking longer than usual. PIA keeps working in the background; come back in a few minutes." : "PIA is reading, writing and checking the first eight discoveries. This page looks again every ten seconds.")
        : data.enabled ? "There are no discoveries ready. They are written in the background, a few at a time." : "Turn Curiosity on and PIA will start writing discoveries in the background."}<//>`}
    ${cards.length > 0 && html`<ol class="cur-set" aria-label="This set">${cards.map((card, index) => html`<${Card} key=${card.id} card=${card} fieldName=${names[card.field]} cursor=${cursor === index} onQuick=${quick} onSave=${save} />`)}</ol>`}
    ${end && html`<footer class="cur-end"><p class="end-line">${end.lines.map((line) => html`<span>${line}</span>`)}</p>
      ${end.action.kind === "new"
        ? html`<div class="form-row"><button class="btn primary" disabled=${busy} onClick=${newSet}>${busy ? "Choosing…" : end.action.label}</button><span class="meta">${end.action.note}</span></div>`
        : html`<p class="meta">${end.action.note}${data.has_earlier ? html` <a class="textlink" href="#/curiosity/sets">Earlier sets</a>` : null}</p>`}</footer>`}
  </div>`;
}

// ---------- earlier sets ----------

export function CuriositySets({ route }) {
  const [sets, setSets] = useState(null);
  const [error, setError] = useState(null);
  const [more, setMore] = useState(false);
  const [busy, setBusy] = useState(false);
  const [names, setNames] = useState({});
  useEffect(() => {
    api.curiosityEarlier().then((result) => { setSets(result.sets); setMore(result.sets.length >= 10); }, (failure) => setError(failure.message));
    api.curiosityProfile().then((profile) => setNames(Object.fromEntries(profile.fields.map((field) => [field.slug, field.name]))), () => {});
  }, []);
  const loadMore = () => {
    setBusy(true);
    api.curiosityEarlier(sets[sets.length - 1].id).then((result) => { setSets([...sets, ...result.sets]); setMore(result.sets.length >= 10); }, (failure) => toast(failure.message, { error: true })).finally(() => setBusy(false));
  };
  return html`<div class="page narrow cur-page">
    <header class="page-head"><h1>Earlier sets</h1><p><a class="textlink" href="#/curiosity">Back to this set</a>. Every discovery you were shown stays here, and none comes back as new.</p></header>
    ${error && html`<${ErrorNote} message=${error} />`}
    ${!sets && !error && html`<${Skeleton} rows=${3} />`}
    ${sets && sets.length === 0 && html`<${Empty} title="No sets yet">Your first set appears on the Curiosity page.<//>`}
    ${sets && sets.map((one) => html`<section class="section tight" key=${one.id}>
      <div class="section-head"><h2>${new Date(one.created_at).toLocaleDateString("en-GB", { weekday: "long", day: "numeric", month: "long" })}</h2><span class="aside">${setSummary(one)}${one.partial ? "  ·  a short set" : ""}</span></div>
      <ul class="feed">${one.cards.map((card) => html`<li class=${"line compact cur-line" + (card.opened ? " read" : "")}><div class="t"><a href=${discoveryHref(card.id)}>${card.title}</a><small>${cardEyebrow(card, names[card.field])}${card.opened ? "  ·  opened" : ""}${card.saved ? "  ·  saved" : ""}</small></div></li>`)}</ul>
    </section>`)}
    ${more && html`<div class="more"><button class="btn" disabled=${busy} onClick=${loadMore}>${busy ? "Loading…" : "Show earlier"}</button></div>`}
  </div>`;
}

// ---------- the discovery page ----------

function MathBlock({ latex }) {
  const box = useRef(null);
  useEffect(() => { if (box.current) renderMath(box.current, latex); }, [latex]);
  return html`<div class="math-box" role="group" ref=${box} aria-label=${"Formula: " + latex}></div>`;
}

function Block({ block }) {
  const epi = epistemicLabel(block);
  return html`<div class=${"blk " + block.type + (epi ? " has-epi " + block.status : "")}>
    ${epi && html`<p class="epi" title=${epi.hint}><b>${epi.label}</b>${epi.refs && html` <span class="refs">from ${epi.refs}</span>`}</p>`}
    ${block.type === "example" && html`<p class="blk-label">Example</p>`}
    ${block.type === "experiment" && html`<p class="blk-label"><${Icon} name="flask" size=${15} /> Try it, or how it was tested</p>`}
    ${block.type === "math" && block.latex && html`<${MathBlock} latex=${block.latex} />`}
    <p>${block.text}</p>
  </div>`;
}

function SourceLink({ source }) {
  const href = sourceHref(source);
  const title = href ? html`<a href=${href} target="_blank" rel="noopener noreferrer">${source.title}</a>` : source.title;
  return html`<li><span class="type">${sourceTypeLabel(source)}</span><span>${title}<small>${sourceLine(source)}</small></span></li>`;
}

function Related({ discovery, refreshBoot }) {
  const [working, setWorking] = useState(null);  // { title, phase }
  const [failure, setFailure] = useState(null);
  useEffect(() => {
    if (!working) return undefined;
    const started = Date.now();
    const timer = setInterval(() => {
      const seconds = (Date.now() - started) / 1000;
      const phase = EXPLORE_PHASES.filter(([from]) => seconds >= from).pop()[1];
      setWorking((now) => now && { ...now, phase });
    }, 1000);
    return () => clearInterval(timer);
  }, [working && working.title]);
  const explore = async (entry) => {
    if (entry.discovery_id) { go(["curiosity", "d", String(entry.discovery_id)]); return; }
    setFailure(null);
    setWorking({ title: entry.title, phase: EXPLORE_PHASES[0][1] });
    try {
      const result = await api.curiosityExplore(discovery.id, entry.title);
      refreshBoot();
      go(["curiosity", "d", String(result.discovery_id)]);
    } catch (error) {
      setFailure({ title: entry.title, message: error.message });
    } finally {
      setWorking(null);
    }
  };
  if (!discovery.related.length) return null;
  return html`<section class="cur-related" aria-labelledby="rel-h"><h2 class="block-title" id="rel-h">Related concepts<span>Explore next writes the one you choose</span></h2>
    <ul>${discovery.related.map((entry) => html`<li>
      <div><b>${entry.title}</b><small>${entry.why}</small>
        ${failure && failure.title === entry.title && html`<small class="bad" role="alert">${failure.message} You can try again later.</small>`}
        ${working && working.title === entry.title && html`<small class="working" role="status" aria-live="polite">${working.phase}</small>`}</div>
      <button class="btn small" disabled=${Boolean(working) || (!entry.discovery_id && !discovery.can_generate)} onClick=${() => explore(entry)}
        title=${!entry.discovery_id && !discovery.can_generate ? "A model key is needed to write a new discovery" : undefined}>${entry.discovery_id ? "Open" : "Explore next"}</button></li>`)}</ul></section>`;
}

function Footer({ discovery, onChange, onSave, onReport }) {
  const [asking, setAsking] = useState(false);
  const [reason, setReason] = useState("");
  const box = useRef(null);
  const setField = (name, value) => onChange({ [name]: toggleChoice(discovery[name], value) });
  useEffect(() => {
    const onKey = (event) => {
      if (!box.current || !box.current.contains(document.activeElement) || event.metaKey || event.ctrlKey || event.altKey) return;
      const option = INTEREST_OPTIONS[Number(event.key) - 1];
      if (option) { event.preventDefault(); onChange({ interest: toggleChoice(discovery.interest, option[0]) }); }
    };
    addEventListener("keydown", onKey);
    return () => removeEventListener("keydown", onKey);
  }, [discovery.interest, onChange]);
  return html`<section class="cur-feedback" ref=${box} aria-labelledby="fb-h">
    <h2 class="block-title" id="fb-h">What did you make of it?<span>Optional. It only tunes what PIA shows you.</span></h2>
    <fieldset><legend>How interesting was it?</legend>
      <div class="choices">${INTEREST_OPTIONS.map(([value, label], index) => html`<label class=${"choice" + (discovery.interest === value ? " on" : "")}>
        <input type="radio" name="interest" value=${value} checked=${discovery.interest === value} onClick=${() => setField("interest", value)} onChange=${() => {}} />${label}<kbd>${index + 1}</kbd></label>`)}</div>
    </fieldset>
    <fieldset><legend>How was the level?</legend>
      <div class="choices">${DIFFICULTY_OPTIONS.map(([value, label]) => html`<label class=${"choice" + (discovery.difficulty === value ? " on" : "")}>
        <input type="radio" name="difficulty" value=${value} checked=${discovery.difficulty === value} onClick=${() => setField("difficulty", value)} onChange=${() => {}} />${label}</label>`)}</div>
    </fieldset>
    <div class="form-row">
      <button class=${"btn small" + (discovery.saved ? " on" : "")} aria-pressed=${discovery.saved} onClick=${onSave}><${Icon} name="bookmark" size=${15} fill=${discovery.saved} />${discovery.saved ? "Saved" : "Save"}</button>
      ${!asking && html`<button class="btn small quiet" onClick=${() => setAsking(true)}>Report a problem</button>`}
    </div>
    ${asking && html`<div class="stack"><fieldset><legend>What is wrong with it?</legend><div class="choices">${REPORT_REASONS.map(([value, label]) => html`<label class=${"choice" + (reason === value ? " on" : "")}>
      <input type="radio" name="reason" value=${value} checked=${reason === value} onChange=${() => setReason(value)} />${label}</label>`)}</div></fieldset>
      ${reason && html`<${InlineConfirm} message="Withdraw this discovery? It will leave your sets and PIA will not show it again." confirmLabel="Withdraw it" onConfirm=${() => onReport(reason)} onCancel=${() => { setAsking(false); setReason(""); }} />`}</div>`}
  </section>`;
}

export function Discovery({ boot, refreshBoot, route, id }) {
  const state = useLoad(() => api.curiosityDiscovery(id, true), [id]);
  const d = state.data;
  const col = useRef(null);
  const total = d ? d.sections.length + (d.open_questions.length ? 1 : 0) : 0;

  // Reading time: active seconds only, and the deepest section reached; one dwell event is sent when the reader leaves.
  useEffect(() => {
    if (!d) return undefined;
    const tracker = new DwellTracker();
    tracker.start(Date.now());
    const touch = () => tracker.activity(Date.now());
    const events = ["scroll", "pointermove", "keydown", "touchstart", "click"];
    events.forEach((name) => addEventListener(name, touch, { passive: true }));
    const timer = setInterval(() => tracker.tick(Date.now(), document.visibilityState === "visible", document.hasFocus()), 1000);
    const flush = () => { const payload = tracker.take(total); if (payload) api.curiosityEvent(d.id, payload, true).catch(() => {}); };
    const onHidden = () => { if (document.visibilityState === "hidden") flush(); };
    document.addEventListener("visibilitychange", onHidden);
    addEventListener("pagehide", flush);
    let observer = null;
    if (typeof IntersectionObserver !== "undefined" && col.current) {
      observer = new IntersectionObserver((entries) => entries.forEach((entry) => { if (entry.isIntersecting) tracker.reached(Number(entry.target.dataset.section)); }), { threshold: 0.1 });
      col.current.querySelectorAll("[data-section]").forEach((node) => observer.observe(node));
    }
    return () => {
      clearInterval(timer);
      events.forEach((name) => removeEventListener(name, touch));
      document.removeEventListener("visibilitychange", onHidden);
      removeEventListener("pagehide", flush);
      if (observer) observer.disconnect();
      flush();
    };
  }, [d && d.id]);

  const change = useCallback(async (patch) => {
    const before = { interest: d.interest, difficulty: d.difficulty };
    state.patch((now) => now && { ...now, ...patch });
    try {
      await api.curiosityFeedback(d.id, patch);
      if ("interest" in patch && patch.interest) toast("Thanks. PIA will use this to choose what you see next.");
    } catch (failure) {
      state.patch((now) => now && { ...now, ...before });
      toast(failure.message, { error: true });
    }
  }, [d && d.id, d && d.interest, d && d.difficulty]);
  const toggleSave = useCallback(async () => {
    const was = d.saved;
    state.patch((now) => now && { ...now, saved: !was });
    try {
      if (was) await api.curiosityUnsave(d.id); else await api.curiositySave(d.id);
      refreshBoot();
      toast(was ? "Removed from Library" : "Saved to Library");
    } catch (failure) {
      state.patch((now) => now && { ...now, saved: was });
      toast(failure.message, { error: true });
    }
  }, [d && d.id, d && d.saved]);
  const report = async (reason) => {
    try {
      await api.curiosityReport(d.id, reason);
      toast("Withdrawn. Thank you for telling PIA.");
      go(["curiosity"]);
    } catch (failure) {
      toast(failure.message, { error: true });
    }
  };

  const current = useRef({});
  current.current = { d, toggleSave };
  useEffect(() => {
    const onKey = (event) => {
      if (document.body.dataset.overlay || event.metaKey || event.ctrlKey || event.altKey || /INPUT|TEXTAREA|SELECT/.test(event.target.tagName)) return;
      const { d: shown, toggleSave: save } = current.current;
      if (!shown) return;
      if (event.key === "j" && shown.next_id) go(["curiosity", "d", String(shown.next_id)]);
      else if (event.key === "k" && shown.previous_id) go(["curiosity", "d", String(shown.previous_id)]);
      else if (event.key === "s") save();
      else return;
      event.preventDefault();
    };
    addEventListener("keydown", onKey);
    return () => removeEventListener("keydown", onKey);
  }, []);

  if (state.error) return html`<div class="page narrow"><${ErrorNote} message=${state.error} retry=${state.reload} /><p><a class="textlink" href="#/curiosity">Back to Curiosity</a></p></div>`;
  if (!d) return html`<div class="page narrow cur-page"><${Skeleton} rows=${3} /></div>`;
  const grounding = d.grounding;
  const groundingHref = grounding && safeUrl(grounding.url);
  const image = d.image;
  return html`<div class="page cur-page">
    <div class="disc-bar">
      <a class="btn small quiet" href="#/curiosity"><${Icon} name="back" size=${15} />This set</a>
      ${d.previous_id && html`<${IconButton} icon="up" label="Previous discovery (K)" onClick=${() => go(["curiosity", "d", String(d.previous_id)])} />`}
      ${d.next_id && html`<${IconButton} icon="down" label="Next discovery (J)" onClick=${() => go(["curiosity", "d", String(d.next_id)])} />`}
      <span class="grow"></span>
      <button class=${"btn small" + (d.saved ? " on" : "")} aria-pressed=${d.saved} onClick=${toggleSave}><${Icon} name="bookmark" size=${15} fill=${d.saved} />${d.saved ? "Saved" : "Save"}</button>
    </div>
    <article class="disc">
      <div class="col" ref=${col}>
        <div class="kicker"><span class="kind"><${Icon} name="compass" size=${15} />${d.field_name}</span><span>${ANGLE_LABELS[d.angle] || ""}</span>
          <span title=${LEVEL_NAMES[d.level]}>Level ${d.level}  ·  ${d.level_name}</span><span>${minutesText(d.minutes)}</span></div>
        <h1>${d.title}</h1>
        <p class="hook">${d.hook}</p>
        <blockquote class="central"><small>The central idea</small>${d.central_idea}</blockquote>
        ${d.sections.map((section, index) => html`<section class="disc-section" data-section=${index} key=${index}>
          <h2>${section.heading}</h2>${section.blocks.map((block) => html`<${Block} block=${block} />`)}</section>`)}
        ${d.open_questions.length > 0 && html`<section class="disc-section" data-section=${d.sections.length}><h2>Open questions</h2>
          ${d.open_questions.map((question) => html`<${Block} block=${{ type: "paragraph", text: question.text, status: question.status, refs: question.refs }} />`)}</section>`}
        ${(d.deeper.length > 0 || d.library.length > 0) && html`<section aria-labelledby="deeper-h"><h2 class="block-title" id="deeper-h">Go deeper<span>${d.deeper.length + d.library.length}</span></h2>
          <ul class="sources">${d.deeper.map((source) => html`<${SourceLink} source=${source} />`)}${d.library.map((source) => html`<li><span class="type">${sourceTypeLabel(source)}</span>
            <span>${source.item_id ? html`<a href=${buildRoute(route.path, { ...route.query, item: source.item_id })}>${source.title}</a>` : source.title}<small>${sourceLine(source)}</small></span></li>`)}</ul></section>`}
        <${Related} discovery=${d} refreshBoot=${refreshBoot} />
        <${Footer} discovery=${d} onChange=${change} onSave=${toggleSave} onReport=${report} />
      </div>
      <aside class="side" aria-label="About this discovery">
        ${image && html`<figure class="lead-image"><img src=${image.url} alt="" loading="lazy" /><figcaption>${[image.credit, image.licence].filter(Boolean).join("  ·  ")}
          ${safeUrl(image.source_url) && html` <a class="textlink" href=${safeUrl(image.source_url)} target="_blank" rel="noopener noreferrer">File page</a>`}</figcaption></figure>`}
        <div><h3>Written from</h3>${grounding
          ? html`<p class="written">${groundingHref ? html`<a class="textlink" href=${groundingHref} target="_blank" rel="noopener noreferrer">Wikipedia, ${grounding.title}</a>` : `Wikipedia, ${grounding.title}`}
            <small>${[d.verification.revision ? `revision ${d.verification.revision}` : "", grounding.licence].filter(Boolean).join("  ·  ")}. ${timeAgo(d.created_at)}.</small></p>` : html`<p class="written">The source article is not recorded.</p>`}</div>
        <div><h3>Sources</h3><ul class="source-ids">${d.sources.filter((source) => source.role !== "library").map((source) => html`<li><b>${source.ref}</b> ${source.title}</li>`)}</ul></div>
        ${verificationNote(d.verification) && html`<div><h3>Checked</h3><p class="written">${verificationNote(d.verification)} <small>PIA checks each statement against its source. It can still be wrong, so the sources are the authority.</small></p></div>`}
        <div><h3>Keys</h3><p class="written"><kbd>J</kbd> <kbd>K</kbd> next and previous, <kbd>S</kbd> save, <kbd>1</kbd> to <kbd>5</kbd> rate (when the question has focus).</p></div>
      </aside>
    </article>
  </div>`;
}

// ---------- the Library's Discoveries tab ----------

export function LibraryDiscoveries() {
  const [filter, setFilter] = useState("saved");
  const state = useLoad(() => (filter === "saved" ? api.curiositySaved() : api.curiosityOpened()), [filter]);
  const [names, setNames] = useState({});
  useEffect(() => { api.curiosityProfile().then((profile) => setNames(Object.fromEntries(profile.fields.map((field) => [field.slug, field.name]))), () => {}); }, []);
  const list = state.data ? state.data.discoveries : [];
  return html`<div>
    <div class="toolbar"><${Segmented} label="Which discoveries" value=${filter} options=${[{ value: "saved", label: "Saved" }, { value: "opened", label: "Opened" }]} onChange=${setFilter} /></div>
    ${state.error && html`<${ErrorNote} message=${state.error} retry=${state.reload} />`}
    ${state.loading && !state.data && html`<${Skeleton} rows=${3} />`}
    ${state.data && list.length === 0 && html`<${Empty} title=${filter === "saved" ? "No discoveries saved" : "No discoveries opened yet"}>${filter === "saved" ? "Save a discovery with the bookmark or the S key and it waits here." : "Discoveries you read appear here, newest first."}<//>`}
    <ul class="feed">${list.map((card) => html`<li class="line compact cur-line" key=${card.id}><div class="t"><a href=${discoveryHref(card.id)}>${card.title}</a>
      <small>${cardEyebrow(card, names[card.field])}${card.saved ? "  ·  saved" : ""}</small></div></li>`)}</ul>
  </div>`;
}

// ---------- the Interests page's Curiosity tab ----------

const PREFERENCES = [{ value: "less", label: "Less" }, { value: "", label: "Normal" }, { value: "more", label: "More" }, { value: "muted", label: "Mute" }];

function Suggestion({ entry, onAccept }) {
  return html`<div class="callout cur-suggest"><span>${entry.text}</span><button class="btn small primary" onClick=${() => onAccept(entry)}>${entry.kind === "raise_space" ? "Raise to Priority" : "Follow it"}</button></div>`;
}

export function CuriosityProfile({ refreshBoot }) {
  const state = useLoad(() => api.curiosityProfile(), []);
  const [asking, setAsking] = useState(false);
  const data = state.data;
  if (state.error) return html`<${ErrorNote} message=${state.error} retry=${state.reload} />`;
  if (!data) return html`<${Skeleton} rows=${5} />`;
  const fail = (failure) => toast(failure.message, { error: true });
  const prefer = (field, value) => api.curiosityField(field.slug, value || null).then(state.reload, fail);
  const setting = (change) => api.curiositySettings(change).then(() => { state.reload(); refreshBoot(); }, fail);
  const accept = async (entry) => {
    try {
      if (entry.kind === "raise_space") await api.weighDomain(entry.domain, 1.5); else await api.rateTopic(entry.topic_id, 2);
      toast(entry.kind === "raise_space" ? `${entry.domain_name} is now a priority space` : `Following ${entry.topic_name}`);
      state.reload(); refreshBoot();
    } catch (failure) { fail(failure); }
  };
  const reset = async () => { try { await api.curiosityReset(); setAsking(false); toast("Curiosity learning reset. Your saved discoveries and history are kept."); state.reload(); } catch (failure) { fail(failure); } };
  const s = data.settings;
  return html`<div>
    ${data.suggestions.map((entry) => html`<${Suggestion} entry=${entry} onAccept=${accept} />`)}
    <section class="panel"><h2>How Curiosity chooses</h2><p class="hint">Curiosity learns separately from your news feeds: what you enjoy here never changes Today. When one of its interests grows strong enough, PIA suggests it above and you decide.</p>
      <div class="form-row"><${Segmented} label="How adventurous" value=${s.exploration} options=${EXPLORATION_OPTIONS} onChange=${(value) => setting({ exploration: value })} /></div>
      <div class="range-row"><label for="spd">Sets a day</label><input id="spd" type="range" min="1" max="5" value=${s.sets_per_day} onChange=${(event) => setting({ sets_per_day: Number(event.target.value) })} /><output>${s.sets_per_day}</output></div>
      <div class="range-row"><label for="lvl">Starting level</label><input id="lvl" type="range" min="1" max="5" value=${s.start_level} onChange=${(event) => setting({ start_level: Number(event.target.value) })} /><output>${s.start_level}</output></div>
      <p class="hint">${LEVEL_NAMES[s.start_level]}. Each field adapts from your difficulty feedback.</p>
      <label class="toggle"><input type="checkbox" checked=${s.enabled} onChange=${(event) => setting({ enabled: event.target.checked })} />Write new discoveries in the background</label></section>
    <section class="panel"><h2>Fields</h2><p class="hint">The bar is how much you seem to enjoy a field, with a quiet band for how sure PIA is. More and Less nudge it; Mute removes the field from every set.</p>
      <div class="cur-fields">${sortFields(data.fields).map((field) => { const bar = fieldBar(field); return html`<div class=${"cur-field " + field.state} key=${field.slug}>
        <div class="nm"><b>${field.name}</b><small>${fieldCaption(field)}</small></div>
        <div class="bar" role="img" aria-label=${`${field.name}: ${bar.mean} out of 100, between ${bar.low} and ${bar.high}`}><i class="band" style=${{ left: bar.low + "%", width: Math.max(1, bar.high - bar.low) + "%" }}></i><i class="mean" style=${{ left: bar.mean + "%" }}></i></div>
        <${Segmented} label=${`Preference for ${field.name}`} value=${field.preference || ""} options=${PREFERENCES} onChange=${(value) => prefer(field, value)} /></div>`; })}</div></section>
    <section class="panel"><h2>What works for you</h2>
      <p class="summary-line">Angles: ${data.angles.length ? data.angles.map((a) => `${ANGLE_LABELS[a.slug]} (${Math.round(a.mean * 100)})`).join(", ") : "nothing learned yet"}.</p>
      <p class="summary-line">Themes: ${data.themes.length ? data.themes.map((t) => t.slug.replace(/-/g, " ")).join(", ") : "nothing learned yet"}.</p></section>
    <section class="panel"><h2>Reset</h2><p class="hint">Clears ratings and reading behaviour so Curiosity starts again from your spaces. Saved discoveries, history and your field choices stay.</p>
      ${asking ? html`<${InlineConfirm} message="Reset what Curiosity has learned? This cannot be undone." confirmLabel="Reset learning" onConfirm=${reset} onCancel=${() => setAsking(false)} />` : html`<div><button class="btn danger" onClick=${() => setAsking(true)}>Reset Curiosity learning</button></div>`}</section>
  </div>`;
}
