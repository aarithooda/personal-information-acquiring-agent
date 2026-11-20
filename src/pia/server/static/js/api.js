// The only module that talks to the server.
import { createSseParser, eventData } from "./sse.js";

export class ApiError extends Error {
  constructor(status, message, code) {
    super(message);
    this.status = status;
    this.code = code || "";   // the server's machine-readable reason where it gives one (for example speech_cap)
  }
}

let onUnauthorised = () => {};
export function setUnauthorisedHandler(handler) {
  onUnauthorised = handler;
}

// The shell shows a banner while the server cannot be reached (a fetch that never gets an answer).
let onReachability = () => {};
export function setReachabilityHandler(handler) {
  onReachability = handler;
}

async function request(method, path, body) {
  let response;
  try {
    response = await fetch(path, {
      method,
      credentials: "same-origin",
      headers: body === undefined ? {} : { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    onReachability(false);
    throw new ApiError(0, "PIA is not reachable. Check that it is running, then try again.");
  }
  onReachability(true);
  if (response.status === 401 && path !== "/api/login") {
    onUnauthorised();
    throw new ApiError(401, "Sign in to continue.");
  }
  let data = null;
  try {
    data = await response.json();
  } catch {
    /* no body */
  }
  if (!response.ok) {
    const detail = data && data.detail;
    const message = typeof detail === "string" ? detail : Array.isArray(detail) ? "That value was not accepted." : `Request failed (${response.status}).`;
    throw new ApiError(response.status, message);
  }
  return data;
}

// POST that answers as a server-sent event stream (a discussion turn). `onEvent(name, data)` is called for every
// event as it arrives. Resolves when the stream ends ({ aborted: true } if `signal` stopped it); rejects with an
// ApiError for a refusal before the stream starts (409 busy, 422, 503...) or a connection that cannot be made.
// A connection that drops mid-stream rejects too, with status 0, after the events received so far were delivered.
async function streamPost(path, body, onEvent, signal) {
  let response;
  try {
    response = await fetch(path, {
      method: "POST", credentials: "same-origin", signal,
      headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
      body: JSON.stringify(body === undefined ? {} : body),
    });
  } catch (failure) {
    if (failure && failure.name === "AbortError") return { aborted: true };
    onReachability(false);
    throw new ApiError(0, "PIA is not reachable. Check that it is running, then try again.");
  }
  onReachability(true);
  if (response.status === 401) {
    onUnauthorised();
    throw new ApiError(401, "Sign in to continue.");
  }
  if (!response.ok) {
    let data = null;
    try { data = await response.json(); } catch { /* no body */ }
    const detail = data && data.detail;
    throw new ApiError(response.status, typeof detail === "string" ? detail : Array.isArray(detail) ? "That message was not accepted." : `Request failed (${response.status}).`);
  }
  const parser = createSseParser((event) => {
    const data = eventData(event);
    if (data !== null) onEvent(event.event, data);
  });
  const decoder = new TextDecoder();
  const reader = response.body.getReader();
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      parser.push(decoder.decode(value, { stream: true }));
    }
    parser.push(decoder.decode());
    parser.end();
  } catch (failure) {
    if (failure && failure.name === "AbortError") return { aborted: true };
    throw new ApiError(0, "The connection was lost while PIA was writing.");
  }
  return { aborted: false };
}

// POST a recording as the raw request body (no multipart). Resolves {text, seconds}. A refusal carries the server's plain-words reason
// (busy free tier, too large, no model); an aborted upload rejects with the browser's AbortError so the caller can tell cancelling from failing.
async function postAudio(path, blob, signal) {
  let response;
  try {
    response = await fetch(path, { method: "POST", credentials: "same-origin", signal, headers: { "Content-Type": blob.type || "audio/webm" }, body: blob });
  } catch (failure) {
    if (failure && failure.name === "AbortError") throw failure;
    onReachability(false);
    throw new ApiError(0, "PIA is not reachable. Check that it is running, then try again.");
  }
  onReachability(true);
  if (response.status === 401) {
    onUnauthorised();
    throw new ApiError(401, "Sign in to continue.");
  }
  let data = null;
  try { data = await response.json(); } catch { /* no body */ }
  if (!response.ok) {
    const detail = data && data.detail;
    throw new ApiError(response.status, typeof detail === "string" ? detail : `The recording could not be transcribed (${response.status}).`);
  }
  return data;
}

// POST one piece of a reply to be spoken. Resolves the WAV as a Blob. A refusal carries the server's `code` (speech_cap, speech_terms_required,
// speech_disabled, speech_failed ...) so the queue can choose its fallback; an aborted request rejects with the browser's AbortError.
async function postSpeak(text, voice, signal) {
  let response;
  try {
    response = await fetch("/api/speech/speak", { method: "POST", credentials: "same-origin", signal, headers: { "Content-Type": "application/json" }, body: JSON.stringify(voice ? { text, voice } : { text }) });
  } catch (failure) {
    if (failure && failure.name === "AbortError") throw failure;
    onReachability(false);
    throw new ApiError(0, "PIA is not reachable. Check that it is running, then try again.");
  }
  onReachability(true);
  if (response.status === 401) {
    onUnauthorised();
    throw new ApiError(401, "Sign in to continue.");
  }
  if (!response.ok) {
    let data = null;
    try { data = await response.json(); } catch { /* no body */ }
    const detail = data && data.detail;
    throw new ApiError(response.status, typeof detail === "string" ? detail : `PIA's voice could not be used (${response.status}).`, data && data.code);
  }
  return response.blob();
}

function query(params) {
  const parts = Object.entries(params || {})
    .filter(([, value]) => value !== undefined && value !== null && value !== "" && value !== false)
    .map(([key, value]) => `${encodeURIComponent(key)}=${encodeURIComponent(value)}`);
  return parts.length ? "?" + parts.join("&") : "";
}

export { streamPost };

export const api = {
  session: () => request("GET", "/api/session"),
  login: (password) => request("POST", "/api/login", { password }),
  logout: () => request("POST", "/api/logout"),
  bootstrap: () => request("GET", "/api/bootstrap"),
  home: () => request("GET", "/api/home"),
  items: (params) => request("GET", "/api/items" + query(params)),
  item: (id) => request("GET", `/api/items/${id}`),
  open: (id) => request("POST", `/api/items/${id}/open`),
  setState: (id, change) => request("POST", `/api/items/${id}/state`, change),
  markRead: (ids) => request("POST", "/api/items/read", { ids }),
  feedback: (id, kind, reason = "") => request("POST", `/api/items/${id}/feedback`, { kind, reason }),
  undoFeedback: (id, kind) => request("DELETE", `/api/items/${id}/feedback/${kind}`),
  brief: (id) => request("POST", `/api/items/${id}/brief`),
  reader: (id) => request("POST", `/api/items/${id}/reader`),
  profile: () => request("GET", "/api/profile"),
  rateTopic: (id, level) => request("PUT", `/api/topics/${id}`, { level }),
  addTopic: (name, domain, level = 2) => request("POST", "/api/topics", { name, domain, level }),
  resetTopic: (id) => request("POST", `/api/topics/${id}/reset`),
  topic: (id) => request("GET", `/api/topics/${id}`),
  weighDomain: (slug, weight) => request("PUT", `/api/domains/${slug}`, { weight }),
  dismissOnboarding: () => request("POST", "/api/onboarding/dismiss"),
  sources: () => request("GET", "/api/sources"),
  inspectSource: (url) => request("POST", "/api/sources/inspect", { url }),
  addSource: (payload) => request("POST", "/api/sources", payload),
  patchSource: (id, change) => request("PATCH", `/api/sources/${id}`, change),
  deleteSource: (id) => request("DELETE", `/api/sources/${id}`),
  discover: () => request("POST", "/api/sources/discover"),
  addOrganisation: (payload) => request("POST", "/api/organisations", payload),
  deleteOrganisation: (id) => request("DELETE", `/api/organisations/${id}`),
  opportunities: (params) => request("GET", "/api/opportunities" + query(params)),
  track: (id, status, notes) => request("PATCH", `/api/opportunities/${id}`, notes === undefined ? { status } : { status, notes }),
  notifications: () => request("GET", "/api/notifications"),
  markSeen: (ids) => request("POST", "/api/notifications/seen", { ids: ids || null }),
  saveNotificationSettings: (settings) => request("PUT", "/api/notifications/settings", settings),
  addDevice: (name) => request("POST", "/api/devices", { name }),
  removeDevice: (id) => request("DELETE", `/api/devices/${id}`),
  createDiscussion: (itemId) => request("POST", `/api/items/${itemId}/discussions`, {}),
  itemDiscussions: (itemId) => request("GET", `/api/items/${itemId}/discussions`),
  discussions: (params) => request("GET", "/api/discussions" + query(params)),
  discussion: (id) => request("GET", `/api/discussions/${id}`),
  patchDiscussion: (id, change) => request("PATCH", `/api/discussions/${id}`, change),
  deletionImpact: (id) => request("GET", `/api/discussions/${id}/deletion-impact`),
  // The server refuses this without confirm=true; the page passes it only after the owner confirmed in the dialog.
  deleteDiscussion: (id, confirmed) => request("DELETE", `/api/discussions/${id}${confirmed === true ? "?confirm=true" : ""}`),
  sendMessage: (id, text, inputMode, onEvent, signal) => streamPost(`/api/discussions/${id}/messages`, { text, input_mode: inputMode || "text" }, onEvent, signal),
  makeRecord: (id) => request("POST", `/api/discussions/${id}/record`, {}),
  deleteRecord: (id) => request("DELETE", `/api/discussions/${id}/record`),
  openSource: (id, sourceId) => request("POST", `/api/discussions/${id}/sources/${sourceId}/open`, {}),
  retryReply: (id, onEvent, signal) => streamPost(`/api/discussions/${id}/retry`, {}, onEvent, signal),
  transcribe: (blob, discussionId, signal) => postAudio("/api/speech/transcribe" + query({ discussion: discussionId }), blob, signal),
  speak: (text, voice, signal) => postSpeak(text, voice, signal),
  discussionSettings: () => request("GET", "/api/discussions/settings"),
  saveDiscussionSettings: (change) => request("PUT", "/api/discussions/settings", change),
  // Reader time for the learning record. Fire and forget (it must survive the page closing), and never an error the owner sees.
  dwell: (id, seconds) => fetch(`/api/items/${id}/dwell`, { method: "POST", credentials: "same-origin", keepalive: true, headers: { "Content-Type": "application/json" }, body: JSON.stringify({ seconds }) }).then(() => null, () => null),
  learning: (params) => request("GET", "/api/learning" + query(params)),
  setConceptOverride: (id, override) => request("PATCH", `/api/learning/concepts/${id}`, { override }),
  hideConcept: (id) => request("DELETE", `/api/learning/concepts/${id}`),
  restoreConcept: (id) => request("PATCH", `/api/learning/concepts/${id}`, { hidden: false }),
  removeEvidence: (id) => request("DELETE", `/api/learning/events/${id}`),
  restoreEvidence: (id) => request("PATCH", `/api/learning/events/${id}`, { removed: false }),
  removeArticleEvidence: (id) => request("DELETE", `/api/learning/item-events/${id}`),
  restoreArticleEvidence: (id) => request("PATCH", `/api/learning/item-events/${id}`, { removed: false }),
  setLearningPaused: (paused) => request("PUT", "/api/learning/settings", { paused }),
  system: () => request("GET", "/api/system"),
  runNow: (force = false) => request("POST", "/api/system/run", { force }),
};
