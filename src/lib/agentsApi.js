import { supabase } from "./supabase.js";

// The Agents API: Beaker's calls, Talon's calls, Quill's calls, Poise's calls
// and the Gmail connection.
// The long ones (Beaker's find, batch and draft, Talon's find) stream
// Server-Sent Events: progress lines for the checklist, then one final event,
// then [DONE]. The server keeps working if the page goes away, so a search or
// a draft that was paid for always ends on the board or refunded. Quill's review
// streams too (its checklist, the draft and the notes that held up, while it
// reads for up to a minute and a half); Quill's other calls are plain JSON. Poise's
// finish and feedback retry stream the same way (fetching the call, reading
// it, the notes that held up, the scores), and finish is asked again until
// the server has read the call. Its start is plain JSON: it hands back a
// one-time signed URL for the voice call (a credential, kept in memory only;
// see src/lib/interview.js).

const BASE = import.meta.env.VITE_LANGGRAPH_CHAT_URL;

/** A refusal or failure from the Agents API. `code` is the server's
 *  detail.error ("no_tries", "gmail_not_connected", ...), or one of this
 *  file's own: "auth", "network", "stream_lost". `message` is fit to show. */
export class AgentApiError extends Error {
  constructor(status, code, message) {
    super(message);
    this.name = "AgentApiError";
    this.status = status;
    this.code = code;
  }
}

const NETWORK = "Could not reach Mentorable. Check your connection and try again.";
const STREAM_LOST = "The connection dropped while Beaker was working. Beaker keeps going without you, so check your board in a minute.";
const SIGN_IN = "Your session ended. Sign in again.";

// The server decides what day it is from the zone saved on the profile. The
// browser's zone is only sent so the first visit has something to save.
function browserZone() {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "";
  } catch {
    return "";
  }
}

async function headers() {
  const { data: { session } } = await supabase.auth.getSession();
  if (!session) throw new AgentApiError(401, "auth", SIGN_IN);
  return {
    "Content-Type": "application/json",
    Authorization: `Bearer ${session.access_token}`,
    "X-Timezone": browserZone(),
  };
}

/** The error a non-2xx response carries: {"detail": {"error", "message"}}.
 *  A 401 is always "auth": the server refused the sign-in itself (revoked or
 *  expired on its side while this browser's session still looks fine), and
 *  its detail is a plain string that no retry will change. */
async function refusal(res) {
  if (res.status === 401) return new AgentApiError(401, "auth", SIGN_IN);
  let json = null;
  try { json = await res.json(); } catch { /* empty or not JSON */ }
  const d = json?.detail;
  return new AgentApiError(
    res.status,
    (d && d.error) || "error",
    (d && d.message) || (typeof d === "string" ? d : "Something went wrong. Try again."),
  );
}

async function call(path, { method = "GET", body, signal } = {}) {
  const h = await headers();
  let res;
  try {
    res = await fetch(`${BASE}${path}`, {
      method, headers: h, signal,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch (e) {
    if (e?.name === "AbortError") throw e;
    throw new AgentApiError(0, "network", NETWORK);
  }
  if (!res.ok) throw await refusal(res);
  try {
    return await res.json();
  } catch {
    return null;
  }
}

const post = (path, body = {}) => call(path, { method: "POST", body });

/** Parse one SSE block ("data: ...\n\n"). Returns the data string, or null
 *  for a comment-only block (": ping"). Multi-line data joins with "\n". */
function blockData(block) {
  const data = [];
  for (const line of block.split("\n")) {
    if (!line || line.startsWith(":")) continue;          // blank or a keep-alive comment
    if (line.startsWith("data:")) data.push(line.slice(line[5] === " " ? 6 : 5));
  }
  return data.length ? data.join("\n") : null;
}

const notFinal = (event) => event.type === "progress" || event.type === "screen";

/**
 * POST a JSON body and read the event stream. `onEvent` gets every event,
 * progress lines included, in order. Resolves with the final event (the
 * last one that is neither a progress line nor a screen event, or whatever
 * `isFinal` accepts). A refusal before the stream starts (nothing left to
 * spend, a bad body, busy) throws AgentApiError with its code; a stream that
 * ends without a final event throws "stream_lost".
 */
async function stream(path, body, onEvent, { signal, isFinal = (e) => !notFinal(e) } = {}) {
  const h = await headers();
  let res;
  try {
    res = await fetch(`${BASE}${path}`, {
      method: "POST", headers: { ...h, Accept: "text/event-stream" }, body: JSON.stringify(body), signal,
    });
  } catch (e) {
    if (e?.name === "AbortError") throw e;
    throw new AgentApiError(0, "network", NETWORK);
  }
  if (!res.ok) throw await refusal(res);
  if (!res.body) throw new AgentApiError(0, "stream_lost", STREAM_LOST);

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let final = null;
  let done = false;

  const handle = (block) => {
    const data = blockData(block);
    if (data === null) return;
    if (data === "[DONE]") { done = true; return; }
    // `event` is declared out here so the catch below never references a
    // name scoped to the try (see the note in mentora.js).
    let event;
    try {
      event = JSON.parse(data);
    } catch {
      return;   // not JSON: nothing the page can use
    }
    if (!event || typeof event !== "object") return;
    try { onEvent?.(event); } catch (e) { console.warn("[agents] onEvent threw:", e); }
    if (isFinal(event)) final = event;
  };

  try {
    while (!done) {
      const { done: ended, value } = await reader.read();
      if (ended) break;
      buffer += decoder.decode(value, { stream: true }).replace(/\r\n?/g, "\n");
      let cut = buffer.indexOf("\n\n");
      while (cut !== -1 && !done) {
        handle(buffer.slice(0, cut));
        buffer = buffer.slice(cut + 2);
        cut = buffer.indexOf("\n\n");
      }
    }
    if (!done && buffer.trim()) handle(buffer);   // a last block without its blank line
  } catch (e) {
    if (e?.name === "AbortError") throw e;
    if (!final) throw new AgentApiError(0, "stream_lost", STREAM_LOST);
  } finally {
    try { reader.releaseLock(); } catch { /* already released */ }
  }

  if (!final) throw new AgentApiError(0, "stream_lost", STREAM_LOST);
  return final;
}

const QUILL_LOST = "The connection dropped while Quill was reading. If the review landed, it shows under Past reviews in a moment.";

/** Quill's review, streamed. The last event is the answer; an error event
 *  becomes the same AgentApiError a plain refusal would be, so the editor
 *  handles both in one place. Anything else as the last event (the stream
 *  cut off after a screen event) is a lost stream. */
async function essayReviewStream(id, onEvent, opts) {
  let final;
  try {
    final = await stream(`/agents/essay/essays/${encodeURIComponent(id)}/review`, {}, onEvent, opts);
  } catch (e) {
    if (e instanceof AgentApiError && e.code === "stream_lost") throw new AgentApiError(0, "stream_lost", QUILL_LOST);
    throw e;
  }
  if (final?.type === "review" || final?.type === "handoff") return final;
  if (final?.type === "error") {
    throw new AgentApiError(0, String(final.error || "server_error"), String(final.message || "") || QUILL_LOST);
  }
  throw new AgentApiError(0, "stream_lost", QUILL_LOST);
}

const POISE_LOST = "The connection dropped while Poise was reading. Poise keeps going, so check this mock again in a minute.";

/** Poise's finish or feedback retry, streamed. The last event is the answer
 *  exactly as the plain JSON was ({status, mock, message, gave_back}, with no
 *  "type"); an error event becomes the AgentApiError a plain refusal would
 *  be; anything else last (the stream cut off after a screen or progress
 *  event) is a lost stream. */
async function interviewStream(path, onEvent, opts) {
  let final;
  try {
    final = await stream(path, {}, onEvent, opts);
  } catch (e) {
    if (e instanceof AgentApiError && e.code === "stream_lost") throw new AgentApiError(0, "stream_lost", POISE_LOST);
    throw e;
  }
  if (final?.type === "error") {
    throw new AgentApiError(0, String(final.error || "server_error"), String(final.message || "") || POISE_LOST);
  }
  if (final && !final.type && typeof final.status === "string") return final;
  throw new AgentApiError(0, "stream_lost", POISE_LOST);
}

// ── Beaker's batch: one find, then the picks drafted together ────────────────
// A find streams progress lines and ends with {find}; a batch streams progress
// lines (ids "<index>:research", "<index>:draft"), one card event per pick as
// it lands ({event: "card", index, status: "drafted" | "failed", ...}), and
// ends with {find, drafted, failed, refunded}. A card event is never the
// final one, so a batch cut off after its cards is still a lost stream: the
// page then reads the find (getFind), where every saved card is.

const isCard = (event) => event.event === "card" || event.type === "card";
const isBatchFinal = (event) => !notFinal(event) && !isCard(event);

/** The AgentApiError a final event that is not a find stands for: the
 *  service's {type: "error", error, message, refunded}, or {error: {error,
 *  message}, refunded}. Status 0, since the stream had started; `refunded`
 *  says whether the unit came back. */
function finalError(final) {
  const e = final?.error;
  const code = (typeof e === "string" && e) || (e && typeof e === "object" && (e.error || e.code)) || "server_error";
  const said = (typeof final?.message === "string" && final.message.trim())
    || (e && typeof e === "object" && typeof e.message === "string" && e.message.trim()) || "";
  const err = new AgentApiError(0, String(code), said || COPY[code] || STREAM_LOST);
  err.refunded = !!(final?.refunded ?? (e && typeof e === "object" ? e.refunded : false));
  return err;
}

/** The find a reply carries, whether wrapped ({find}) or not. */
const findOf = (r) => (r?.find && typeof r.find === "object" ? r.find : r && typeof r === "object" && r.id ? r : null);

async function findPeople(goal, { onEvent, signal } = {}) {
  const final = await stream("/agents/outreach/find", { goal }, onEvent,
    { signal, isFinal: isBatchFinal });
  const find = final?.find && typeof final.find === "object" ? final.find : null;
  if (find) return { ...final, find };
  throw finalError(final);
}

async function getFind(findId) {
  const find = findOf(await call(`/agents/outreach/finds/${encodeURIComponent(findId)}`));
  if (!find) throw new AgentApiError(0, "server_error", COPY.server_error);
  return find;
}

async function draftBatch(findId, { picks, purpose, voice, length, note } = {}, { onEvent, signal } = {}) {
  const body = {
    picks: (Array.isArray(picks) ? picks : []).map((p) => ({ index: p.index, choice: p.choice === "inbox" ? "inbox" : "person" })),
    purpose, voice, length, note: typeof note === "string" ? note : "",
  };
  const final = await stream(`/agents/outreach/finds/${encodeURIComponent(findId)}/draft`, body, onEvent,
    { signal, isFinal: isBatchFinal });
  const find = final?.find && typeof final.find === "object" ? final.find : null;
  if (find) return { ...final, find };
  throw finalError(final);
}

export const agentsApi = {
  /** What is left to spend (finds, drafts, sends today and in all, writes),
   *  the per-card limits, Gmail, the open find and any open try. */
  status:           ()                 => call("/agents/outreach/status"),
  googleStatus:     ()                 => call("/agents/google/status"),
  /** -> { url }. The caller sends the browser there (window.location.href). */
  googleConnect:    (returnTo)         => post("/agents/google/connect", { return_to: returnTo }),
  googleDisconnect: ()                 => post("/agents/google/disconnect"),
  /** Saves the connection Google just granted, as the signed-in student. */
  googleFinish:     (code)             => post("/agents/google/finish", { code }),
  /** SSE: search for 10 to 15 people who fit a goal. Resolves to {find}
   *  (the find as getFind gives it); a find that failed or found too few
   *  throws AgentApiError with the server's code, message and `refunded`, as
   *  a refusal before the stream does (with its HTTP status). `opts`:
   *  { onEvent, signal }. */
  findPeople,
  /** One of the student's finds: {id, status, goal, purpose_hint,
   *  candidates, cards: {"<index>": {contact_id, status, address_kind, message}}}. */
  getFind,
  /** SSE: draft the picks ([{index, choice: "person" | "inbox"}]) with one
   *  purpose, voice, length and note. Card events go to `onEvent` as each
   *  lands. Resolves to {find, drafted, failed, refunded}; throws as findPeople
   *  does. `opts`: { onEvent, signal }. */
  draftBatch,
  /** SSE. Resolves to {type: "draft" | "question" | "ambiguous" | "error"}.
   *  `opts`: { signal }. */
  draft:            (body, onEvent, opts) => stream("/agents/outreach/draft", body, onEvent, opts),
  rewrite:          (id, body)         => post(`/agents/outreach/contacts/${encodeURIComponent(id)}/rewrite`, body),
  followup:         (id)               => post(`/agents/outreach/contacts/${encodeURIComponent(id)}/followup`),
  send:             (id, body)         => post(`/agents/outreach/contacts/${encodeURIComponent(id)}/send`, body),

  // Talon, the opportunity finder.
  /** Finds, searches and rechecks left, the limits, the prefill, and any open find. */
  finderStatus:     ()                 => call("/agents/finder/status"),
  /** SSE. Resolves to {type: "results"} or {type: "error"}. `opts`:
   *  { signal }. */
  finderFind:       (body, onEvent, opts) => stream("/agents/finder/find", body, onEvent, opts),
  /** -> { item, changed, gone }. */
  finderRecheck:    (id)               => post(`/agents/finder/items/${encodeURIComponent(id)}/recheck`),

  // Quill, the essay owl. Essays are created here (the server holds the cap
  // of 8); their words are then saved straight to the database (src/lib/essay.js).
  /** Reviews, record searches and brainstorm turns left, essays used, the
   *  limits, and how much is on the record. */
  essayStatus:      ()                 => call("/agents/essay/status"),
  /** -> { essay }. */
  essayCreate:      (body)             => post("/agents/essay/essays", body),
  /** Saves the essay's current text as a version. -> { version }. */
  essaySnapshot:    (id)               => post(`/agents/essay/essays/${encodeURIComponent(id)}/versions`),
  /** SSE: Quill's checklist and screen go to `onEvent` as they come. ->
   *  { type: "review", review, version, usage }, or { type: "handoff",
   *  message, usage } when the writing called for help rather than notes.
   *  A review that did not land throws AgentApiError with the server's code,
   *  as a refusal before the stream does. */
  essayReview:      (id, onEvent, opts) => essayReviewStream(id, onEvent, opts),
  /** Areas from the student's record. -> { topics, usage }. */
  essayFindTopics:  ()                 => post("/agents/essay/topics/find"),
  /** One turn of the brainstorm. -> { done, message, fallback, handoff, topic, usage }. */
  essayTalk:        (body)             => post("/agents/essay/talk", body),
  essayOpenGoogleDoc: (url)            => post("/agents/essay/import/google", { url }),

  // Poise, the interview heron. Mocks are created here (the server spends the
  // budget and asks ElevenLabs for the call); the list and the reports are
  // then read straight from the database (src/lib/interview.js).
  /** Mocks left (null when the budget could not be read), the limits, the
   *  call's length and warning, and any mock still to finish (`live_ids`). */
  interviewStatus:   ()                => call("/agents/interview/status"),
  /** -> { mock, signed_url, overrides, dynamic_variables, max_seconds,
   *  warn_seconds }. The signed URL is a credential: hold it in memory only. */
  interviewStart:    (body)            => post("/agents/interview/mocks", body),
  /** SSE, idempotent: Poise's checklist and screen go to `onEvent` (optional)
   *  as it fetches and reads the call. -> { status: "pending" | "done" |
   *  "no_feedback" | "refunded" | "handoff", mock, message, gave_back }. Ask
   *  again while "pending". A settled mock answers with no other events. */
  interviewFinish:   (id, onEvent, opts) => interviewStream(`/agents/interview/mocks/${encodeURIComponent(id)}/finish`, onEvent, opts),
  /** SSE. Another try at the notes for a mock left without them. Same answer
   *  as finish; a refusal (not retryable, busy, no retries) is still plain HTTP. */
  interviewFeedback: (id, onEvent, opts) => interviewStream(`/agents/interview/mocks/${encodeURIComponent(id)}/feedback`, onEvent, opts),
};

// ── Plain copy for every refusal ──────────────────────────────────────────────
// What the student reads when a call is refused. Where the server's message
// carries a detail this cannot know (a date, the address, which rule the
// email broke), the server's words are shown instead.

const COPY = {
  auth: SIGN_IN,
  network: NETWORK,
  stream_lost: STREAM_LOST,
  server_error: "Something went wrong. Try again.",
  error: "Something went wrong. Try again.",
  not_available: "Beaker is not available right now.",
  busy: "Beaker is already working on this. Give it a moment.",
  budget_unavailable: "Beaker couldn't check your limits just now. Try again in a minute.",
  timed_out: "Beaker took too long this time. Please try again.",
  changed: "That email changed while Beaker was working, so Beaker left it alone. Try again if you still want a rewrite.",
  too_short: "That email is already short. Try another rewrite, or edit it yourself.",

  // Starting an outreach
  NO_FINDS: "You have used both of your searches. Your board still works: add people by hand, or write to someone you have in mind.",
  NO_DRAFTS: "You have used all the drafts this demo allows.",
  bad_picks: "Pick between 1 and 10 people from the list who don't have a draft yet.",
  find_not_ready: "That list isn't ready for drafts right now. Open it again from your board in a moment.",
  no_tries: "You have used both of your tries. Your board still works: add people by hand, edit drafts and send what's ready.",
  no_searches: "Beaker has run all the searches this demo allows. Your board still works: add people by hand, edit your drafts and send what's ready.",
  bad_goal: "Describe your goal in 8 to 300 characters.",
  bad_person: "Add the name of the person you want to write to.",
  bad_purpose: "Pick what you would like from this person.",
  bad_candidate: "Pick one of the people on the list.",
  no_try: "That outreach was not found. Start a new one.",
  try_closed: "That outreach is already finished. Start a new one.",
  card_deleted: "That card was deleted, so Beaker cannot finish this one.",
  search_failed: "Beaker could not finish searching just now. Please try again in a minute.",
  no_candidates: "Beaker could not find anyone who fits that goal. Try describing it another way.",
  not_found: "Beaker could not find enough about that person to write an email with sources.",
  draft_failed: "Beaker could not write a draft that follows the rules this time. Please try again.",

  // The draft
  no_contact: "That contact was not found. It may have been deleted.",
  bad_style: "Pick one of the rewrite options.",
  no_research: "Beaker can only rewrite an email it researched.",
  already_sent: "This email has already been sent, so it can't be rewritten.",
  empty: "There is no email to rewrite yet. Write a few lines first.",
  rewrites_spent: "You've used all 3 rewrites for this email. You can still edit it yourself.",
  rewrite_failed: "Beaker couldn't rewrite it just now. Your email is unchanged, and the rewrite wasn't counted.",
  no_writes: "You've used all the rewrites and follow-up drafts this demo allows. You can still edit the email yourself.",

  // Follow-ups
  not_sent: "Send your first email, or mark it as sent, before drafting a follow-up.",
  followups_spent: "You've sent both follow-ups for this contact.",
  followup_drafts_spent: "You've used all 3 follow-up drafts for this contact. You can still write one yourself.",
  no_email: "Add the email you sent to this card first, so Beaker can follow up on it.",
  followup_failed: "Beaker couldn't write a follow-up just now. It wasn't counted, so try again in a minute.",
  too_soon: "It's too soon to follow up. Give them at least 10 days after your last email.",

  // Sending
  gmail_not_connected: "Connect Gmail to send from your own address.",
  gmail_reconnect: "Your Gmail connection stopped working. Connect Gmail again to send.",
  not_configured: "Sending with Gmail isn't set up yet. You can still copy the email or open it in your mail app.",
  bad_kind: "Something went wrong. Try again.",
  bad_content: "Beaker can't send this as it is. Check that the subject and body are filled in, under the word limit, and free of phone numbers, addresses and [placeholders].",
  bad_address: "That email address does not look right. Check it and try again.",
  personal_address: "That looks like a personal address. Beaker only sends to a school or work address, or to one published on the person's own page.",
  already_emailed: "You've already emailed this person. Beaker sends one first email to each address.",
  SEND_LIMIT: "That's 10 today. Send the rest tomorrow.",
  send_failed: "Gmail didn't send the email. Nothing went out, so try again in a minute.",
  send_unconfirmed: "Gmail didn't confirm the send, so it may have gone out. Beaker won't send this one again. Check your Gmail Sent folder, and if it isn't there, copy the email or open it in your mail app, then press Mark as sent.",

  // Connecting Gmail
  expired: "That Gmail connection took too long to finish. Connect again.",
  wrong_account: "That Gmail connection was started from a different Mentorable account, so it was not saved. Connect Gmail again from your own account.",
};

// ── Back from Google ──────────────────────────────────────────────────────────
// Google returns the browser with ?gmail=confirm&code=... when the student
// granted access, ?gmail=no_send when they left the send permission unticked,
// or ?gmail=denied|error. A confirm is finished here, as the
// signed-in student: the server only saves it if they are the one who started
// it. One call per code, even if the page mounts twice.

const finishing = new Map();

/** "connected" | "denied" | "no_send" | "error" | "expired" | "wrong_account", or "" when
 *  the page was not opened by Google's redirect. */
export async function finishGmailReturn(search, api = agentsApi) {
  let q;
  try { q = new URLSearchParams(search || ""); } catch { return ""; }
  const g = q.get("gmail") || "";
  if (g === "denied" || g === "no_send" || g === "error") return g;
  if (g !== "confirm") return "";
  const code = (q.get("code") || "").slice(0, 200);
  if (!code) return "error";
  if (!finishing.has(code)) {
    finishing.set(code, api.googleFinish(code).then(
      () => "connected",
      (e) => (e?.code === "wrong_account" || e?.code === "expired" ? e.code : "error"),
    ));
  }
  return finishing.get(code);
}

// Refusals whose server message names the specifics (the date, the address,
// the rule the email broke). Shown as the server wrote them.
const SERVER_WORDS = new Set([
  "bad_goal", "bad_content", "bad_address", "personal_address", "already_emailed", "too_soon", "SEND_LIMIT",
  "not_sent", "card_deleted", "followups_spent", "search_failed", "no_candidates", "not_found", "draft_failed",
  "timed_out", "no_searches", "changed", "too_short", "already_sent", "budget_unavailable",
  "NO_FINDS", "NO_DRAFTS", "bad_picks", "find_not_ready", "busy", "bad_purpose",
]);

/** The copy to show for an AgentApiError, a final {type: "error"} event, or
 *  anything else thrown. Also exported as outreachErrorMessage. */
export function agentErrorMessage(err) {
  if (!err) return COPY.error;
  const code = err.code || err.error || "";
  const server = typeof err.message === "string" ? err.message.trim() : "";
  if (SERVER_WORDS.has(code) && server) return server;
  if (COPY[code]) return COPY[code];
  return server || COPY.error;
}
export { agentErrorMessage as outreachErrorMessage };

// ── Talon's refusals ──────────────────────────────────────────────────────────
// Every Talon message comes from the server, already in Talon's name, so the
// page shows it as written. Only the failures the server can't word (no
// sign-in, no connection, a stream cut off mid-search) use copy from here.

const FINDER_STREAM_LOST = "The connection dropped while Talon was searching. Talon keeps going without you, so check your board in a minute.";

/** The copy to show for a Talon refusal: an AgentApiError, a final {type:
 *  "error"} event from a find, a FinderError from the board (src/lib/finder.js),
 *  or anything else thrown (a bug's own message is never shown). */
export function finderErrorMessage(err) {
  if (!err) return COPY.error;
  const code = err.code || err.error || "";
  if (code === "auth") return SIGN_IN;
  if (code === "network") return NETWORK;
  if (code === "stream_lost") return FINDER_STREAM_LOST;
  // "error": a refusal without Talon's {error, message} detail (a bare 404
  // while the backend is mid-deploy, say), whose words are the framework's.
  if (code === "error") return COPY.error;
  const worded = err instanceof AgentApiError || err.type === "error" || err.name === "FinderError";
  const server = worded && typeof err.message === "string" ? err.message.trim() : "";
  return server || COPY.error;
}

// ── Quill's refusals ──────────────────────────────────────────────────────────
// Like Talon's: every Quill message comes from the server in Quill's name, so
// the page shows it as written. Only no sign-in and no connection use the
// shared copy from here.

/** The copy to show for a Quill refusal: an AgentApiError, an EssayError from
 *  the desk's own reads and writes (src/lib/essay.js), or anything else
 *  thrown (a bug's own message is never shown). */
export function essayErrorMessage(err) {
  if (!err) return COPY.error;
  const code = err.code || err.error || "";
  if (code === "auth") return SIGN_IN;
  if (code === "network") return NETWORK;
  // "error": a refusal without Quill's {error, message} detail (a bare 404
  // while the backend is mid-deploy, say), whose words are the framework's.
  if (code === "error") return COPY.error;
  const worded = err instanceof AgentApiError || err.name === "EssayError";
  const server = worded && typeof err.message === "string" ? err.message.trim() : "";
  return server || COPY.error;
}

// ── Poise's refusals ──────────────────────────────────────────────────────────
// Like Quill's: every Poise message comes from the server in Poise's name, so
// the page shows it as written. Only no sign-in and no connection use the
// shared copy from here.

/** The copy to show for a Poise refusal: an AgentApiError, an InterviewError
 *  from the mock list's own reads and deletes (src/lib/interview.js), or
 *  anything else thrown (a bug's own message is never shown). */
export function interviewErrorMessage(err) {
  if (!err) return COPY.error;
  const code = err.code || err.error || "";
  if (code === "auth") return SIGN_IN;
  if (code === "network") return NETWORK;
  // "error": a refusal without Poise's {error, message} detail (a bare 404
  // while the backend is mid-deploy, say), whose words are the framework's.
  if (code === "error") return COPY.error;
  const worded = err instanceof AgentApiError || err.name === "InterviewError";
  const server = worded && typeof err.message === "string" ? err.message.trim() : "";
  return server || COPY.error;
}

/** True when the refusal means the sign-in itself is gone: the page should
 *  offer the way back to /auth rather than "try again". */
export function needsSignIn(err) {
  return (err?.code || err?.error) === "auth";
}

/** True for the refusals that mean "connect (or reconnect) Gmail first". */
export function needsGmail(err) {
  const code = err?.code || err?.error;
  return code === "gmail_not_connected" || code === "gmail_reconnect";
}
