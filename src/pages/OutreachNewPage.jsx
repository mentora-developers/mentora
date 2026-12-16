import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AnimatePresence } from "framer-motion";
import { requireUser } from "../lib/auth.js";
import { agentsApi, agentErrorMessage, finishGmailReturn } from "../lib/agentsApi.js";
import { BEAKER_LINES } from "../lib/agents/registry.js";
import StepRail from "../components/agents/StepRail.jsx";
import { MascotSays } from "../components/agents/SpeechBubble.jsx";
import { ArrowGlyph } from "../components/agents/Icons.jsx";
import { BG, SANS, TEXT, TEXT_MUTED, ringVar, useAgentInk } from "../components/agents/agentUi.js";
import { Button, Card, Notice, SR_ONLY, readLocal, textOnPage, writeLocal } from "../components/agents/outreach/flowUi.jsx";
import WhoStep from "../components/agents/outreach/WhoStep.jsx";
import ShortlistStep from "../components/agents/outreach/ShortlistStep.jsx";
import PickStep from "../components/agents/outreach/PickStep.jsx";
import DetailsStep from "../components/agents/outreach/DetailsStep.jsx";
import BatchStep, { mergeCard, mergeFindCards, reviewPath } from "../components/agents/outreach/BatchStep.jsx";
import ResearchStep from "../components/agents/outreach/ResearchStep.jsx";
import BeakerAtWork from "../components/agents/outreach/BeakerAtWork.jsx";
import GmailConnectSheet from "../components/agents/outreach/GmailConnectSheet.jsx";
import { mergeProgress } from "../components/agents/outreach/ProgressChecklist.jsx";
import { mergeScreen } from "../components/agents/screen/screenModel.js";
import {
  DEFAULT_LENGTH, DEFAULT_VOICE, GOAL_MAX, NAME_MAX, NOTE_MAX, ORG_MAX, PICK_MAX, PURPOSES, URL_MAX, VOICES,
  researchBlock, unitsOf,
} from "../components/agents/outreach/options.js";
import Spinner from "../components/common/Spinner.jsx";
import { SIDEBAR_WIDTH } from "../components/common/Sidebar.jsx";
import { useIsMobile } from "../hooks/useIsMobile.js";

// New outreach: one decision per screen, with the step rail on top and
// Beaker beside each step. Two paths share it.
//
// A goal: Who (the goal box) -> Finding (one search, streamed as a real
// checklist) -> Pick (tick who to write to, 10 to 15 real people) -> Details
// (once for the whole batch) -> Drafting (every pick researched and written,
// a few at a time, each card appearing as it lands) -> the review queue,
// where each email is sent with its own tap. Nothing is ever sent from here.
//
// A named person: Who -> Details -> research and draft -> its review page,
// with the look-alike pick and Beaker's one question as before.
//
// Query: ?goal= or ?name=&org=&url= prefill the Who step (the board's "Draft
// with Beaker"), ?find=<id> resumes a find at the
// pick (or the drafting, once it has drafts; the page puts it there itself so
// a reload lands back in the flow), and ?purpose=&voice=&note= carry what the
// chat advisor already asked. ?try=<id> resumes a named-person draft from
// status (a look-alike pick or Beaker's question still waiting).
// ?gmail=connected|denied|no_send|error is Google sending the student back.
//
// The Who step's "Help me figure it out" (GoalQuiz) writes a goal into the
// box and, from the same answers, preselects the purpose on Details and, for
// organisations, the person or inbox default on Pick (`reach`). Both are kept
// in the saved flow so a trip to Google keeps them.

// The real calls. The page takes them as one object so it can be driven with
// made-up data when checking it by hand (see CollegeListPage).
const REAL_API = { requireUser, ...agentsApi };

const RETURN_TO = "/agents/outreach/new";
const BOARD = "/agents/outreach";
const INTRO_KEY = (uid) => `mentorable.outreachIntroSeen.${uid}`;
const FLOW_KEY = (uid) => `mentorable.outreachFlow.${uid}`;
const PICKS_KEY = (findId) => `mentorable.outreachPicks.${findId}`;

// Reading the find again while the server works without a stream: every few
// seconds, for a little longer than the server's own deadlines
// (service.FIND_DEADLINE 60 s, BATCH_DEADLINE 240 s).
const POLL_MS = 4000;
const FIND_WAIT_MS = 90_000;
const BATCH_WAIT_MS = 270_000;

const GMAIL_RETURN = {
  connected: { tone: "success", text: (email) => `Gmail is connected${email ? ` as ${email}` : ""}. Beaker only sends an email when you press Send.` },
  denied: { tone: "warn", text: () => "Gmail wasn't connected. That's okay: you can copy each email or open it in your mail app. To send from here later, connect again and leave the send box ticked." },
  no_send: { tone: "warn", text: () => "Gmail wasn't connected because the “Send email on your behalf” box was left unticked on Google's screen. Connect again and tick it. Until then, you can copy each email or open it in your mail app." },
  error: { tone: "warn", text: () => "Google didn't finish connecting your Gmail. You can try again when you send, or copy the email instead." },
  expired: { tone: "warn", text: () => "That Gmail connection took too long to finish. Connect again when you're ready to send." },
  wrong_account: { tone: "warn", text: () => "That Gmail connection was started from a different Mentorable account, so it wasn't saved. Connect Gmail again from your own account." },
};

const isKey = (list, key) => list.some((o) => o.key === key);

function readParams(search) {
  let q;
  try { q = new URLSearchParams(search || ""); } catch { q = new URLSearchParams(); }
  const get = (k, max) => (q.get(k) || "").slice(0, max);
  return {
    goal: get("goal", GOAL_MAX), name: get("name", NAME_MAX), org: get("org", ORG_MAX), url: get("url", URL_MAX),
    try: get("try", 64), gmail: get("gmail", 16), find: get("find", 64),
    purpose: get("purpose", 32), voice: get("voice", 32), note: get("note", NOTE_MAX),
  };
}

function readFlow(uid) {
  try {
    const raw = sessionStorage.getItem(FLOW_KEY(uid));
    sessionStorage.removeItem(FLOW_KEY(uid));
    const v = raw ? JSON.parse(raw) : null;
    return v && typeof v === "object" ? v : null;
  } catch {
    return null;
  }
}
function saveFlow(uid, flow) {
  try { sessionStorage.setItem(FLOW_KEY(uid), JSON.stringify(flow)); } catch { /* the flow starts fresh on return */ }
}

// The picks of the batch running for a find, so a reload mid-batch still
// shows a row for every pick (the server only keeps the drafts it finished).
function readPicks(findId) {
  try {
    const v = JSON.parse(sessionStorage.getItem(PICKS_KEY(findId)) || "null");
    if (!Array.isArray(v)) return [];
    return v.filter((p) => p && Number.isInteger(p.index) && (p.choice === "person" || p.choice === "inbox"))
      .slice(0, PICK_MAX);
  } catch {
    return [];
  }
}
function savePicks(findId, picks) {
  try { sessionStorage.setItem(PICKS_KEY(findId), JSON.stringify(picks)); } catch { /* the rows come from the drafts instead */ }
}

/** True when a refusal came before anything ran: an HTTP refusal, no
 *  connection at all, or no sign-in. After the stream starts, errors carry
 *  status 0 and a server code. */
const refusedBefore = (e) => (e?.status > 0) || e?.code === "network" || e?.code === "auth";

const hasDrafts = (find) => Object.values(find?.cards || {}).some((c) => c && (c.contact_id || c.status === "drafted"));

// What Beaker says while it searches for people (the research lines are about
// one person; these are about finding many).
const FIND_SAYINGS = [
  "Scanning the coastline for people who fit your goal.",
  "Only keeping people I can link to a real page.",
  "Leaving out anyone already on your board.",
  "Lining up the ones worth writing to.",
];

export default function OutreachNewPage({ navigate, api = REAL_API, search }) {
  const isMobile = useIsMobile();
  const ink = useAgentInk();
  const params = useMemo(() => readParams(search ?? (typeof window !== "undefined" ? window.location.search : "")), [search]);

  const [phase, setPhase] = useState("loading");   // loading | ready | error
  const [userId, setUserId] = useState(null);
  const [status, setStatus] = useState(null);
  const [notice, setNotice] = useState(null);       // { tone, text }
  const [sheet, setSheet] = useState(null);         // null | "intro"

  // who | finding | pick | details | drafting (a goal); who | shortlist | details | research (a named person)
  const [step, setStep] = useState("who");
  const [mode, setMode] = useState(params.goal || params.find ? "goal" : "person");
  const [person, setPerson] = useState({ name: params.name, organization: params.org, url: params.url });
  const [goal, setGoal] = useState(params.goal);
  const [choices, setChoices] = useState(() => ({
    purpose: isKey(PURPOSES, params.purpose) ? params.purpose : null,
    voice: isKey(VOICES, params.voice) ? params.voice : DEFAULT_VOICE,
    length: DEFAULT_LENGTH,
    note: params.note,
  }));
  // The question card's pick for organisations: "person", "inbox", or null
  // (Beaker's own suggestion for each).
  const [reach, setReach] = useState(null);

  // The goal path.
  const [find, setFind] = useState(null);          // the find, as getFind gives it
  const [picks, setPicks] = useState([]);          // [{ index, choice }]
  const [cards, setCards] = useState({});          // { [index]: card }, from the stream and the find
  const [batchLines, setBatchLines] = useState([]);
  const [lost, setLost] = useState(false);         // the batch stream dropped; reading the find instead
  const [waiting, setWaiting] = useState(null);    // null | "find" | "batch" | "lostFind": reading again on a timer
  const [stalled, setStalled] = useState(false);   // the timer ran out before the server finished
  const [checking, setChecking] = useState(false);

  // The named-person path.
  const [tryId, setTryId] = useState(null);
  const [candidates, setCandidates] = useState([]);   // look-alikes, when a name matched several
  const [pick, setPick] = useState(null);
  const [question, setQuestion] = useState("");
  const [answer, setAnswer] = useState("");
  const [answerError, setAnswerError] = useState(null);

  const [running, setRunning] = useState(null);     // null | "find" | "batch" | "draft"
  const [lines, setLines] = useState([]);
  const [shots, setShots] = useState([]);       // what Beaker opened, for its screen
  const [failure, setFailure] = useState(null);     // { code, message, refunded, from }
  const [stepError, setStepError] = useState(null);

  const abortRef = useRef(null);
  const headingRef = useRef(null);
  const firstStep = useRef(true);
  const alive = useRef(true);
  const findIdSeen = useRef(null);     // a find id a stream event carried, before its final event
  const openBefore = useRef(null);     // the open find before a search, to tell a new one from it
  // The router hands over a new navigate when the address changes; the
  // callbacks below read the latest one, so they (and the timer that uses
  // them) stay the same across that change.
  const navRef = useRef(navigate);
  navRef.current = navigate;

  const finds = unitsOf(status, "finds");
  const drafts = unitsOf(status, "drafts");
  const gmail = status?.gmail || { configured: false, connected: false, email: null };
  const openTry = status?.open_try || null;
  const openFind = status?.open_find && typeof status.open_find === "object" && status.open_find.id ? status.open_find : null;

  // ── Loading ────────────────────────────────────────────────────────────────

  const refreshStatus = useCallback(async () => {
    try {
      const s = await api.status();
      if (alive.current) setStatus(s);
      return s;
    } catch {
      return null;   // keep what we have
    }
  }, [api]);

  /** Puts ?find=<id> in the address (or takes it out), so a reload lands back
   *  in this find. The prefill keys stay as they were, so the route does not
   *  start the page over. */
  const setFindParam = useCallback((id) => {
    let q;
    try { q = new URLSearchParams(window.location.search); } catch { q = new URLSearchParams(); }
    if (id) q.set("find", id); else q.delete("find");
    q.delete("gmail"); q.delete("code");
    const qs = q.toString();
    navRef.current?.(`${RETURN_TO}${qs ? `?${qs}` : ""}`, { replace: true });
  }, []);

  /** Shows a find where it stands: still searching, given back, ready to
   *  pick from, or drafting (and drafted). */
  const showFind = useCallback((f) => {
    if (!f?.id) return;
    setFind(f);
    setMode("goal");
    if (typeof f.goal === "string" && f.goal) setGoal(f.goal.slice(0, GOAL_MAX));
    setCards((prev) => mergeFindCards(prev, f));
    setChoices((c) => (c.purpose || !isKey(PURPOSES, f.purpose_hint) ? c : { ...c, purpose: f.purpose_hint }));
    setFailure(null); setStepError(null); setStalled(false);
    if (f.status === "searching") {
      setStep("finding");
      setWaiting("find");
      return;
    }
    if (f.status === "refunded" || f.status === "failed") {
      setFind(null); setCards({}); setPicks([]); setWaiting(null);
      setNotice({ tone: "info", text: "That search didn't turn up enough people, so it was given back. Try describing your goal another way." });
      setStep("who");
      setFindParam(null);
      return;
    }
    if (f.status === "drafting" || f.status === "done" || hasDrafts(f)) {
      setPicks((prev) => (prev.length ? prev : readPicks(f.id)));
      setStep("drafting");
      setWaiting(f.status === "drafting" ? "batch" : null);
      return;
    }
    setWaiting(null);
    setStep("pick");
  }, [setFindParam]);

  /** Opens a find by id: the ?find= link, the open find from status. */
  const openFindById = useCallback(async (id) => {
    let f = null;
    try {
      f = await api.getFind(id);
    } catch (e) {
      if (!alive.current) return false;
      setNotice({ tone: "info", text: e?.code === "not_found"
        ? "That list wasn't found. Start a new one here, or check your board."
        : agentErrorMessage(e) });
      setFindParam(null);
      return false;
    }
    if (!alive.current) return false;
    showFind(f);
    return true;
  }, [api, showFind, setFindParam]);

  const resumeTry = useCallback((open) => {
    setTryId(open.id);
    setMode("person");
    setFailure(null); setStepError(null); setLines([]); setShots([]); setPick(null);
    if (open.pending_question) {
      setQuestion(open.pending_question); setAnswer(""); setAnswerError(null);
      setStep("research");
      return true;
    }
    const list = Array.isArray(open.candidates) ? open.candidates : [];
    if (list.length) {
      setCandidates(list);
      setStep("shortlist");
      return true;
    }
    setTryId(null);
    return false;
  }, []);

  useEffect(() => {
    let cancelled = false;
    alive.current = true;
    (async () => {
      let user = null;
      try { user = await api.requireUser(); } catch { user = null; }
      if (cancelled) return;
      if (!user) { navigate?.("/auth"); return; }
      setUserId(user.id);
      // Back from Google: finish the connection first, so the status below sees it.
      const gmailOutcome = await finishGmailReturn(search ?? window.location.search, api);
      if (cancelled) return;
      let s = null;
      try {
        s = await api.status();
      } catch (e) {
        console.error("[outreach] status failed:", e?.code || "error");
        if (!cancelled) setPhase("error");
        return;
      }
      if (cancelled) return;
      setStatus(s);

      // Back from Google: say how it went, and put back what was typed.
      let findId = params.find;
      const back = GMAIL_RETURN[gmailOutcome];
      if (back) {
        setNotice({ tone: back.tone, text: back.text(s?.gmail?.email) });
        writeLocal(INTRO_KEY(user.id), "1");
        const flow = readFlow(user.id);
        if (flow) {
          if (flow.mode === "goal" || flow.mode === "person") setMode(flow.mode);
          if (typeof flow.goal === "string") setGoal(flow.goal.slice(0, GOAL_MAX));
          if (flow.person && typeof flow.person === "object") {
            setPerson({
              name: String(flow.person.name || "").slice(0, NAME_MAX),
              organization: String(flow.person.organization || "").slice(0, ORG_MAX),
              url: String(flow.person.url || "").slice(0, URL_MAX),
            });
          }
          if (!findId && typeof flow.find === "string") findId = flow.find.slice(0, 64);
          if (flow.reach === "person" || flow.reach === "inbox") setReach(flow.reach);
          if (isKey(PURPOSES, flow.purpose)) setChoices((c) => ({ ...c, purpose: flow.purpose }));
        }
        navigate?.(findId ? `${RETURN_TO}?find=${encodeURIComponent(findId)}` : RETURN_TO, { replace: true });
      }

      if (findId) {
        await openFindById(findId);
        if (cancelled) return;
      } else if (params.try) {
        const open = s?.open_try;
        const resumed = open && open.id === params.try ? resumeTry(open) : false;
        if (!resumed) {
          setNotice(open && open.id === params.try
            ? { tone: "info", text: "Beaker is still working on that one, or it stopped partway. Check your board in a minute." }
            : { tone: "info", text: "That outreach is already finished. You'll find it on your board." });
        }
      }

      // Nothing can be started (no drafts left): no intro yet.
      if (!back && !researchBlock(s) && !readLocal(INTRO_KEY(user.id))) setSheet("intro");
      setPhase("ready");
    })();
    return () => { cancelled = true; };
    // Runs once per visit: the query is read on arrival.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [api]);

  // A stream still running when the student leaves keeps going on the server
  // (the find or the drafts land on the board); the page just stops listening.
  useEffect(() => () => {
    alive.current = false;
    abortRef.current?.abort();
  }, []);

  // New step: back to the top, and focus on the step's heading so a screen
  // reader hears where it is.
  useEffect(() => {
    if (firstStep.current) { firstStep.current = false; return; }
    try { window.scrollTo({ top: 0 }); } catch { /* old browsers */ }
    headingRef.current?.focus?.();
  }, [step]);

  // ── Reading again while the server works without a stream ──────────────────
  // "find": a find still searching (opened by link, or found after a dropped
  // stream). "batch": drafts still being written after the stream dropped or
  // the page was reloaded. "lostFind": a search whose stream dropped before
  // its id arrived; status names it once it is ready.

  const onPolled = useRef(null);
  onPolled.current = (f) => {
    if (!f?.id) return;
    if (waiting === "find") {
      if (f.status !== "searching") { showFind(f); if (f.status !== "refunded" && f.status !== "failed") setFindParam(f.id); }
      return;
    }
    setFind(f);
    setCards((prev) => mergeFindCards(prev, f));
    if (f.status !== "drafting") { setWaiting(null); setLost(false); refreshStatus(); }
  };

  useEffect(() => {
    if (!waiting) return undefined;
    const id = find?.id;
    if (waiting !== "lostFind" && !id) return undefined;
    let stop = false;
    let timer = null;
    const started = Date.now();
    const limit = waiting === "batch" ? BATCH_WAIT_MS : FIND_WAIT_MS;
    const tick = async () => {
      if (stop) return;
      try {
        if (waiting === "lostFind") {
          const s = await api.status();
          if (stop) return;
          setStatus(s);
          const f = s?.open_find;
          if (f?.id && f.id !== openBefore.current) {
            setFindParam(f.id);
            showFind(f);
            return;
          }
        } else {
          const f = await api.getFind(id);
          if (stop) return;
          onPolled.current?.(f);
          if (waiting === "find" ? f?.status !== "searching" : f?.status !== "drafting") return;
        }
      } catch { /* try again on the next beat */ }
      if (stop) return;
      if (Date.now() - started > limit) { setWaiting(null); setStalled(true); return; }
      timer = setTimeout(tick, POLL_MS);
    };
    timer = setTimeout(tick, waiting === "batch" ? 0 : POLL_MS);
    return () => { stop = true; clearTimeout(timer); };
  }, [waiting, find?.id, api, showFind, setFindParam]);

  // ── Small actions ──────────────────────────────────────────────────────────

  // Only the sheet's own buttons mark the ground rules as read. A stray tap
  // on the backdrop, or Escape, closes it for now and it comes back next time.
  const closeIntro = () => {
    if (userId) writeLocal(INTRO_KEY(userId), "1");
    setSheet(null);
  };
  const dismissIntro = () => setSheet(null);

  const connectGmail = async () => {
    if (userId) {
      writeLocal(INTRO_KEY(userId), "1");
      saveFlow(userId, { mode, goal, person, find: find?.id || null, purpose: choices.purpose, reach });
    }
    const res = await api.googleConnect(RETURN_TO);
    if (!res?.url) throw new Error("Google did not answer. Try again.");
    window.location.href = res.url;
  };

  /** "Check again": read the find (or status, for a lost search) now. */
  const checkNow = async () => {
    if (checking) return;
    setChecking(true);
    try {
      if (find?.id) {
        const f = await api.getFind(find.id);
        if (!alive.current) return;
        if (f.status === "searching" || f.status === "drafting") {
          setStalled(false);
          setWaiting(f.status === "searching" ? "find" : "batch");
          setFind(f);
          setCards((prev) => mergeFindCards(prev, f));
        } else if (step === "finding") {
          showFind(f);
          setFindParam(f.id);
        } else {
          setStalled(false);
          onPolled.current?.(f);
        }
      } else {
        const s = await refreshStatus();
        const f = s?.open_find;
        if (f?.id && f.id !== openBefore.current) {
          setFindParam(f.id);
          showFind(f);
        } else {
          setStalled(false);
          setWaiting("lostFind");
        }
      }
    } catch (e) {
      if (alive.current) setStepError(agentErrorMessage(e));
    } finally {
      if (alive.current) setChecking(false);
    }
  };

  // ── Streams ────────────────────────────────────────────────────────────────

  const onEvent = useCallback((ev) => {
    if (typeof ev?.find_id === "string" && ev.find_id) findIdSeen.current = ev.find_id;
    setLines((prev) => mergeProgress(prev, ev));
    setShots((prev) => mergeScreen(prev, ev));
  }, []);

  const onBatchEvent = useCallback((ev) => {
    setBatchLines((prev) => mergeProgress(prev, ev));
    setCards((prev) => mergeCard(prev, ev));
  }, []);

  const listen = () => {
    abortRef.current?.abort();
    const ctl = new AbortController();
    abortRef.current = ctl;
    return ctl;
  };

  const runFind = async () => {
    if (running) return;
    const ctl = listen();
    openBefore.current = openFind?.id || null;
    findIdSeen.current = null;
    setStepError(null); setFailure(null); setLines([]); setShots([]); setFind(null); setCards({}); setPicks([]);
    setWaiting(null); setStalled(false); setLost(false); setNotice(null);
    setStep("finding");
    setRunning("find");
    try {
      const res = await api.findPeople(goal.trim(), { onEvent, signal: ctl.signal });
      if (!alive.current) return;
      setFindParam(res.find.id);
      showFind(res.find);
    } catch (e) {
      if (e?.name === "AbortError" || !alive.current) return;
      if (refusedBefore(e)) {
        // Refused before it started (no searches, busy, a bad goal): nothing was spent.
        setStepError(agentErrorMessage(e));
        setStep("who");
      } else if (e?.code === "stream_lost") {
        // The search keeps going on the server. Look for it there.
        setFailure({ code: e.code, message: agentErrorMessage(e), refunded: false, from: "find" });
        const seen = findIdSeen.current;
        if (seen) { setFind({ id: seen, status: "searching", candidates: [], cards: {} }); setWaiting("find"); }
        else setWaiting("lostFind");
      } else {
        setFailure({ code: e?.code || "search_failed", message: agentErrorMessage(e), refunded: !!e?.refunded, from: "find" });
      }
    } finally {
      if (abortRef.current === ctl) { setRunning(null); refreshStatus(); }
    }
  };

  const runBatch = async () => {
    if (running || !find?.id || !picks.length) return;
    const ctl = listen();
    const findId = find.id;
    const indexes = new Set(picks.map((p) => p.index));
    setStepError(null); setFailure(null); setLost(false); setStalled(false); setWaiting(null); setBatchLines([]);
    // A pick drafted again (after a failure) starts with a clean row.
    setCards((prev) => Object.fromEntries(Object.entries(prev).filter(([k, v]) => !indexes.has(Number(k)) || v?.contact_id)));
    savePicks(findId, picks);
    setStep("drafting");
    setRunning("batch");
    try {
      const res = await api.draftBatch(findId, {
        picks, purpose: choices.purpose, voice: choices.voice, length: choices.length, note: choices.note.trim(),
      }, { onEvent: onBatchEvent, signal: ctl.signal });
      if (!alive.current) return;
      setFind(res.find);
      setCards((prev) => mergeFindCards(prev, res.find));
    } catch (e) {
      if (e?.name === "AbortError" || !alive.current) return;
      const code = e?.code;
      const message = agentErrorMessage(e);
      if (refusedBefore(e)) {
        // Nothing was spent. Back to where the student can fix it.
        if (code === "busy") {
          setWaiting("batch");
        } else if (code === "find_not_ready") {
          setNotice({ tone: "info", text: message });
          openFindById(findId);
        } else if (code === "bad_picks" || code === "NO_DRAFTS") {
          setStepError(message);
          setStep("pick");
        } else {
          setStepError(message);
          setStep("details");
        }
      } else if (code === "stream_lost") {
        setLost(true);
        setWaiting("batch");
      } else {
        // The batch stopped partway (timed out, a server error). Whatever it
        // finished is saved; read the find for it.
        setStepError(message);
        setWaiting("batch");
      }
    } finally {
      if (abortRef.current === ctl) { setRunning(null); refreshStatus(); }
    }
  };

  /** `from`: where a refusal before the stream sends the student back to. */
  const runDraft = async (body, from) => {
    if (running) return;
    const ctl = listen();
    setStepError(null); setFailure(null); setAnswerError(null); setLines([]); setShots([]);
    setStep("research");
    setRunning("draft");
    try {
      const final = await api.draft(body, onEvent, { signal: ctl.signal });
      if (final?.type === "draft" && final.contact?.id) {
        try { if (userId) sessionStorage.removeItem(FLOW_KEY(userId)); } catch { /* nothing saved */ }
        navigate?.(`/agents/outreach/${final.contact.id}`);
        return;
      }
      if (final?.type === "question") {
        setTryId(final.try_id || body.try_id);
        setQuestion(final.question || "One quick question before I write.");
        setAnswer("");
        return;
      }
      if (final?.type === "ambiguous" && Array.isArray(final.candidates) && final.candidates.length) {
        setTryId(final.try_id);
        setCandidates(final.candidates);
        setPick(null);
        setStep("shortlist");
        return;
      }
      setFailure({ code: final?.error || "draft_failed", message: agentErrorMessage(final), refunded: !!final?.refunded, from: "draft" });
      if (final?.refunded) { setTryId(null); setCandidates([]); setPick(null); setQuestion(""); }
    } catch (e) {
      if (e?.name === "AbortError") return;
      const code = e?.code;
      const message = agentErrorMessage(e);
      if (code === "stream_lost" || code === "card_deleted") {
        setFailure({ code, message, refunded: code === "card_deleted", from: "draft" });
        setQuestion("");
        if (code === "card_deleted") { setTryId(null); setCandidates([]); setPick(null); }
      } else if (from === "question") {
        setAnswerError(message);
      } else if (code === "bad_person" || code === "try_closed" || code === "no_try") {
        setTryId(null); setCandidates([]); setPick(null);
        setStepError(message);
        setStep("who");
      } else if (code === "bad_candidate") {
        setStepError(message);
        setStep(candidates.length ? "shortlist" : "who");
      } else {
        setStepError(message);
        setStep(from === "pick" ? "shortlist" : "details");
      }
    } finally {
      if (abortRef.current === ctl) { setRunning(null); refreshStatus(); }
    }
  };

  const choiceBody = () => ({
    purpose: choices.purpose, voice: choices.voice, length: choices.length,
    student_note: choices.note.trim(), answer: null,
  });

  const submitDetails = () => {
    if (mode === "goal") { runBatch(); return; }
    if (tryId && pick !== null) {
      runDraft({ try_id: tryId, candidate_index: pick, person: null, ...choiceBody() }, "details");
    } else {
      runDraft({
        try_id: null, candidate_index: null, ...choiceBody(),
        person: { name: person.name.trim(), organization: person.organization.trim(), url: person.url.trim() },
      }, "details");
    }
  };

  /** A look-alike picked (the named-person path). */
  const onPickLookalike = (index) => {
    setPick(index);
    setStepError(null);
    // Picked in the same visit: the details are already chosen.
    if (choices.purpose) {
      runDraft({ try_id: tryId, candidate_index: index, person: null, ...choiceBody() }, "pick");
    } else {
      setStep("details");
    }
  };

  const onPicked = (next) => {
    setPicks(next);
    setStepError(null);
    setStep("details");
  };

  const submitAnswer = (skip = false) => {
    runDraft({ try_id: tryId, candidate_index: null, person: null, ...choiceBody(), answer: skip ? "" : answer.trim() }, "question");
  };

  const startOver = () => {
    abortRef.current?.abort();
    setRunning(null);
    setTryId(null); setCandidates([]); setPick(null); setQuestion(""); setFailure(null); setStepError(null);
    setLines([]); setShots([]); setBatchLines([]);
    setFind(null); setPicks([]); setCards({}); setWaiting(null); setStalled(false); setLost(false);
    if (params.find || find) setFindParam(null);
    setStep("who");
  };

  /** The question card's goal was used: preselect what its answers say. */
  const onQuiz = ({ purpose, reach: next }) => {
    if (isKey(PURPOSES, purpose)) setChoices((c) => ({ ...c, purpose }));
    setReach(next === "person" || next === "inbox" ? next : null);
  };

  const continueWho = () => {
    setStepError(null);
    if (mode === "goal") { runFind(); return; }
    setTryId(null); setCandidates([]); setPick(null);
    setStep("details");
  };

  const openDraft = (contactId) => {
    if (contactId) navigate?.(reviewPath(contactId, find?.id));
  };

  // ── Layout ─────────────────────────────────────────────────────────────────

  const pagePad = {
    minHeight: "100vh", background: BG, fontFamily: SANS, boxSizing: "border-box",
    padding: isMobile ? "1.25rem 1rem 6rem" : "2.25rem 2rem 4rem",
    paddingLeft: isMobile ? "1rem" : `calc(${SIDEBAR_WIDTH} + 2rem)`,
    ...ringVar(ink),
  };

  if (phase !== "ready") {
    return (
      <div data-sidebar-offset style={{ ...pagePad, display: "flex", alignItems: "center", justifyContent: "center" }}>
        {phase === "loading" ? (
          <div role="status" style={{ display: "flex", alignItems: "center", gap: 10, color: TEXT_MUTED, fontWeight: 600 }}>
            <Spinner size={22} color={ink.text} /> Loading
          </div>
        ) : (
          <div style={{ maxWidth: 440, textAlign: "center" }}>
            <MascotSays state="thinking" size={80} layout="stack">{BEAKER_LINES.error}</MascotSays>
            <p style={{ margin: "16px 0", color: TEXT_MUTED, lineHeight: 1.6 }}>
              We could not reach Beaker. Nothing has been spent.
            </p>
            <Button kind="primary" onClick={() => window.location.reload()}>Try again</Button>
          </div>
        )}
      </div>
    );
  }

  const goalPath = mode === "goal";
  const steps = goalPath ? [
    { key: "who", label: "Who" },
    { key: "finding", label: "Find" },
    { key: "pick", label: "Pick" },
    { key: "details", label: "Details" },
    { key: "drafting", label: "Write" },
    { key: "review", label: "Review" },
  ] : [
    { key: "who", label: "Who" },
    ...(candidates.length > 0 ? [{ key: "shortlist", label: "Pick one" }] : []),
    { key: "details", label: "Details" },
    { key: "research", label: "Research" },
    { key: "review", label: "Review" },
  ];
  const stepLabel = steps.find((s) => s.key === step)?.label || "";
  const picked = pick !== null ? candidates[pick] : null;
  const who = goalPath ? null
    : picked ? { name: picked.name, organization: picked.organization }
    : person.name.trim() ? { name: person.name.trim(), organization: person.organization.trim() } : null;

  const failureActions = () => {
    if (failure?.code === "stream_lost") {
      return [
        ...(failure.from === "find" ? [{ label: "Check for my list", kind: "primary", onClick: checkNow }] : []),
        { label: "Go to your board", kind: failure.from === "find" ? "secondary" : "primary", onClick: () => navigate?.(BOARD) },
        { label: "Start again", onClick: startOver },
      ];
    }
    return [
      { label: failure?.from === "find" ? "Change my goal" : "Start again", kind: "primary", onClick: startOver },
      { label: "Back to your board", onClick: () => navigate?.(BOARD) },
    ];
  };

  const resumableTry = openTry && openTry.mode !== "goal" && !openFind && step === "who" && !running
    && (openTry.pending_question || openTry.candidates?.length);
  const resumableFind = openFind && step === "who" && !running && openFind.id !== find?.id;
  const stillSearching = step === "finding" && running !== "find" && !failure;

  return (
    <div data-sidebar-offset style={pagePad}>
      <div style={{ maxWidth: 760, margin: "0 auto", width: "100%" }}>
        <button type="button" className="ag-focus" onClick={() => navigate?.(BOARD)}
          style={{ display: "inline-flex", alignItems: "center", gap: 8, minHeight: 44, padding: "0 6px", marginLeft: -6,
            border: "none", background: "none", cursor: "pointer", fontFamily: SANS, fontSize: "0.98rem", fontWeight: 700,
            color: textOnPage(ink), borderRadius: 10 }}>
          <ArrowGlyph size={16} style={{ transform: "scaleX(-1)" }} />
          Your board
        </button>
        <h1 style={{ margin: "6px 0 18px", fontFamily: SANS, fontWeight: 800, fontSize: isMobile ? "1.9rem" : "2.3rem",
          color: ink.title, letterSpacing: "-0.03em", lineHeight: 1.1 }}>
          New outreach
        </h1>

        <StepRail steps={steps} current={step} />

        <h2 ref={headingRef} tabIndex={-1} style={{ ...SR_ONLY }}>{stepLabel}</h2>

        {notice && (
          <Notice tone={notice.tone} onDismiss={() => setNotice(null)} style={{ marginTop: 18 }}>{notice.text}</Notice>
        )}

        <div style={{ marginTop: 22 }}>
          {step === "who" && (
            <div style={{ display: "flex", flexDirection: "column", gap: 18 }}>
              <MascotSays state="idle" size={80} layout="auto">
                Who should this cold email go to? Name someone you have in mind, or give me a goal and I'll find 10 to 15
                real people for you to pick from.
              </MascotSays>
              {resumableFind && (
                <Card style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 12 }}>
                  <p style={{ flex: "1 1 260px", margin: 0, fontSize: "1rem", color: TEXT, lineHeight: 1.55, fontWeight: 600,
                    overflowWrap: "anywhere" }}>
                    {openFind.status === "drafting"
                      ? "Beaker is writing emails from your last list."
                      : openFind.goal ? `Your list for "${openFind.goal}" is still waiting for your picks.`
                      : "Your last list is still waiting for your picks."}
                    {" "}Picking up costs nothing more.
                  </p>
                  <Button kind="secondary" onClick={() => { setFindParam(openFind.id); showFind(openFind); }}>
                    Pick up where you left off
                  </Button>
                </Card>
              )}
              {resumableTry && (
                <Card style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 12 }}>
                  <p style={{ flex: "1 1 260px", margin: 0, fontSize: "1rem", color: TEXT, lineHeight: 1.55, fontWeight: 600 }}>
                    {openTry.pending_question
                      ? "Beaker asked you a question on your last outreach and is waiting for your answer."
                      : "Beaker found a few people with that name and is waiting for you to pick one."}
                    {" "}Picking up costs nothing more.
                  </p>
                  <Button kind="secondary" onClick={() => resumeTry(openTry)}>Pick up where you left off</Button>
                </Card>
              )}
              <WhoStep mode={mode} onMode={(m) => { setMode(m); setStepError(null); }}
                person={person} onPerson={(patch) => setPerson((p) => ({ ...p, ...patch }))}
                goal={goal} onGoal={setGoal} finds={finds} drafts={drafts} busy={!!running} error={stepError}
                onContinue={continueWho} onBoard={() => navigate?.(BOARD)} onQuiz={onQuiz} />
            </div>
          )}

          {step === "finding" && (
            running === "find" ? (
              <BeakerAtWork lines={lines} shots={shots} isMobile={isMobile} sayings={FIND_SAYINGS}
                note="Finding real people usually takes under a minute. If you leave, the list waits for you here." />
            ) : stillSearching ? (
              <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
                <MascotSays state={stalled ? "thinking" : "flying"} size={80} layout="auto">
                  {stalled
                    ? "This search is taking longer than usual. It may still land, so check again in a minute."
                    : "I'm still out looking for people who fit your goal. Your list shows up here as soon as it's ready."}
                </MascotSays>
                <Card role="status" style={{ display: "flex", alignItems: "center", gap: 12 }}>
                  {!stalled && <Spinner size={20} color={ink.text} />}
                  <p style={{ margin: 0, fontSize: "1rem", fontWeight: 600, color: TEXT, lineHeight: 1.55 }}>
                    {stalled ? "Beaker hasn't finished this search yet." : "Still searching. This page checks again every few seconds."}
                  </p>
                </Card>
                {stepError && <Notice tone="error">{stepError}</Notice>}
                <div style={{ display: "flex", flexWrap: "wrap", gap: 10 }}>
                  <Button kind={stalled ? "primary" : "secondary"} onClick={checkNow} busy={checking}>Check again</Button>
                  <Button kind="quiet" onClick={() => navigate?.(BOARD)}>Back to your board</Button>
                </div>
              </div>
            ) : (
              <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
                <ResearchStep view="error" failure={failure} lines={lines} shots={shots} isMobile={isMobile}
                  actions={failureActions()} />
                {failure?.code === "stream_lost" && (
                  <p role="status" style={{ margin: 0, fontSize: "0.95rem", color: TEXT_MUTED, lineHeight: 1.5 }}>
                    {waiting === "lostFind" || waiting === "find"
                      ? "Looking for your list every few seconds. It opens here when it's ready."
                      : stalled ? "Your list hasn't shown up yet. Check again in a minute, or look on your board." : ""}
                  </p>
                )}
              </div>
            )
          )}

          {step === "pick" && find && (
            <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
              {stepError && <Notice tone="error">{stepError}</Notice>}
              <PickStep key={find.id} find={find} draftsLeft={drafts ? drafts.left : null} initialPicks={picks} prefer={reach}
                onContinue={onPicked} onBack={startOver} busy={!!running} />
              <p style={{ margin: 0, fontSize: "0.93rem", color: TEXT_MUTED, lineHeight: 1.5 }}>
                Changing your goal starts a new search, which uses one of your searches. Picking from this list uses only
                drafts, one per email.
              </p>
            </div>
          )}

          {step === "shortlist" && (
            failure ? (
              <ResearchStep view="error" failure={failure} lines={lines} shots={shots} isMobile={isMobile} actions={failureActions()} />
            ) : (
              <>
                {stepError && <Notice tone="error" style={{ marginBottom: 14 }}>{stepError}</Notice>}
                <ShortlistStep candidates={candidates} kind="ambiguous" goal="" onPick={onPickLookalike} busy={!!running}
                  onBack={startOver} backLabel="None of these" />
              </>
            )
          )}

          {step === "details" && (
            <div style={{ display: "flex", flexDirection: "column", gap: 18 }}>
              <MascotSays state="idle" size={80} layout="auto">
                {goalPath
                  ? "A few quick choices, once for the whole batch, so every email says what you mean in a voice that sounds like you."
                  : BEAKER_LINES.details}
              </MascotSays>
              <DetailsStep who={who} batch={goalPath ? picks.length : 0}
                onChangeWho={() => setStep(goalPath ? "pick" : picked ? "shortlist" : "who")}
                changeLabel={goalPath ? "Change who" : "Change"}
                choices={choices} onChoices={(patch) => setChoices((c) => ({ ...c, ...patch }))}
                charge={goalPath || !(tryId && pick !== null)} drafts={drafts} busy={!!running} error={stepError}
                onSubmit={submitDetails} />
            </div>
          )}

          {step === "drafting" && find && (
            <div style={{ display: "flex", flexDirection: "column", gap: 14 }}>
              {stepError && <Notice tone="error" onDismiss={() => setStepError(null)}>{stepError}</Notice>}
              <BatchStep find={find} picks={picks} cards={cards} lines={batchLines} running={running === "batch"}
                lost={(lost || stalled) && find.status === "drafting"} checking={checking}
                onReview={openDraft} onOpen={openDraft} onRefresh={checkNow}
                onPickMore={() => { setPicks([]); setStepError(null); setStep("pick"); }}
                onBoard={() => navigate?.(BOARD)} />
            </div>
          )}

          {step === "research" && (
            <ResearchStep
              view={running === "draft" ? "running" : failure ? "error" : question ? "question" : "running"}
              lines={lines} shots={shots} isMobile={isMobile} question={question} answer={answer} onAnswer={setAnswer}
              onSubmitAnswer={() => submitAnswer(false)} onSkip={() => submitAnswer(true)}
              busy={!!running} failure={failure} actions={failureActions()}
              answerError={answerError ? <Notice tone="error">{answerError}</Notice> : null} />
          )}
        </div>
      </div>

      <AnimatePresence>
        {sheet === "intro" && (
          <GmailConnectSheet key="intro" reason="first" gmail={gmail} showSafety onConnect={connectGmail}
            onClose={closeIntro} onDismiss={dismissIntro} />
        )}
      </AnimatePresence>
    </div>
  );
}
