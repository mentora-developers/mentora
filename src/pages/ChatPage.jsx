import { useState, useEffect, useRef, useCallback } from "react";
import { motion, AnimatePresence } from "framer-motion";
import { supabase } from "../lib/supabase.js";
import { streamChatResponse } from "../lib/mentora.js";
import { CHAT_MODELS, loadChatModel, saveChatModel } from "../lib/chatModels.js";
import { getCache, setCache, getKnownUserId, setKnownUserId } from "../lib/cache.js";
import { getActiveChat, setActiveChat, isChatGenerating, markChatGenerating, clearChatGenerating } from "../lib/liveState.js";
import { fetchUsage, LIMITS } from "../lib/usage.js";
import LimitModal from "../components/common/LimitModal.jsx";
import { SIDEBAR_WIDTH } from "../components/common/Sidebar.jsx";
import Drawer from "../components/common/Drawer.jsx";
import { useIsMobile } from "../hooks/useIsMobile.js";
import { useTheme } from "../lib/ThemeContext.jsx";
import { runResearch, summarizeResearchForHistory, ResearchLimitError } from "../lib/research.js";
import { readableOn } from "../lib/theme.js";
import { useAgentInk } from "../components/ui/tokens.js";
import { NAVY, SG, JK, STREAMING_CSS, IconSearch, AgentAvatar, Message } from "../components/chat/ChatMessage.jsx";
import { foldAgentEvent, deleteOfferFrom, saveMessagePatch } from "../lib/chatOffers.js";

const HISTORY_W = 252;

const SUGGESTIONS = [
  { label: "What should I work on this week?" },
  { label: "How do I make my application stand out?" },
  { label: "What skills should I be building right now?" },
  { label: "Help me think through my career options" },
];

// ─── Helpers ──────────────────────────────────────────────────────────────────

function groupChatsByDate(sessions) {
  const now = new Date();
  const result = { Today: [], Yesterday: [], "This Week": [], "This Month": [], Older: [] };
  sessions.forEach((s) => {
    const diffDays = (now - new Date(s.updated_at)) / 86400000;
    if (diffDays < 1)       result["Today"].push(s);
    else if (diffDays < 2)  result["Yesterday"].push(s);
    else if (diffDays < 7)  result["This Week"].push(s);
    else if (diffDays < 30) result["This Month"].push(s);
    else                    result["Older"].push(s);
  });
  return result;
}

function formatTime(iso) {
  return new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function timeAgo(iso) {
  const diff = (Date.now() - new Date(iso)) / 1000;
  if (diff < 60)     return "Just now";
  if (diff < 3600)   return `${Math.floor(diff / 60)}m ago`;
  if (diff < 86400)  return `${Math.floor(diff / 3600)}h ago`;
  if (diff < 172800) return "Yesterday";
  return `${Math.floor(diff / 86400)}d ago`;
}

function sessionTitle(session) {
  if (session.title) return session.title;
  const firstUser = session.messages?.find((m) => m.role === "user");
  return firstUser?.content?.split("\n")[0]?.slice(0, 60) || "New conversation";
}

// ─── Icons ────────────────────────────────────────────────────────────────────
const IconPlus  = ({ size = 14, color = "currentColor" }) => (
  <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke={color} strokeWidth="2.5" strokeLinecap="round">
    <line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/>
  </svg>
);
const IconTrash = ({ size = 13, color = "currentColor" }) => (
  <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke={color} strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14H6L5 6"/><path d="M10 11v6M14 11v6"/><path d="M9 6V4h6v2"/>
  </svg>
);
const IconEdit  = ({ size = 13, color = "currentColor" }) => (
  <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke={color} strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <path d="M11 4H4a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-7"/>
    <path d="M18.5 2.5a2.121 2.121 0 0 1 3 3L12 15l-4 1 1-4 9.5-9.5z"/>
  </svg>
);
const IconCheck = ({ size = 12, color = "currentColor" }) => (
  <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke={color} strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round">
    <polyline points="20 6 9 17 4 12"/>
  </svg>
);

// ─── InputBar ─────────────────────────────────────────────────────────────────

const MAX_INPUT = 2000;

// Strip control characters before sending to the API
function sanitizeChatInput(text) {
  return text.replace(/[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]/g, "").trim();
}

// ─── The chat bar ─────────────────────────────────────────────────────────────
// A rounded input with only a send button inside, and a quiet row under it:
// the model, the mode (Chat or Research) and a ring showing how much of the
// current mode's allowance is used.

const BAR_INK = "#141413";
const BAR_INK_2 = "#494742";
const BAR_MUTED = "#6a6760";
const BAR_AMBER = "#b45309";

const CHATBAR_CSS = `
.chatbar { transition: border-color 0.18s, box-shadow 0.18s; }
.chatbar:focus-within { border-color: rgba(var(--accent-rgb),0.45) !important;
  box-shadow: 0 0 0 4px rgba(var(--accent-rgb),0.08), 0 10px 30px rgba(20,20,19,0.07) !important; }
.chatbar textarea::placeholder { color: #8a877f; }
.chatbar-trigger { transition: background 0.15s, color 0.15s; }
.chatbar-trigger:hover:not(:disabled), .chatbar-trigger[aria-expanded="true"] { background: rgba(20,20,19,0.05); color: ${BAR_INK}; }
.chatbar-item:hover:not(:disabled), .chatbar-item:focus-visible { background: rgba(var(--accent-rgb),0.07); outline: none; }
.chatbar-trigger:focus-visible, .chatbar-send:focus-visible { outline: 3px solid var(--chatbar-ring); outline-offset: 2px; }
.chatbar-send { transition: transform 0.12s, background 0.18s; }
.chatbar-send:active:not(:disabled) { transform: scale(0.94); }
.chatbar-pop { animation: chatbarPop 0.14s cubic-bezier(0.22,1,0.36,1); }
@keyframes chatbarPop { from { opacity: 0; transform: translateY(4px); } to { opacity: 1; transform: none; } }
@media (prefers-reduced-motion: reduce) { .chatbar-pop { animation: none; } .chatbar-send:active:not(:disabled) { transform: none; } }
`;

const Chevron = () => (
  <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.6"
    strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><path d="M6 9l6 6 6-6" /></svg>
);

/** Closes a popover on an outside click or Escape (focus goes back to its button). */
function usePopover(open, setOpen, wrapRef, buttonRef) {
  useEffect(() => {
    if (!open) return undefined;
    const onDown = (e) => { if (!wrapRef.current?.contains(e.target)) setOpen(false); };
    const onKey = (e) => { if (e.key === "Escape") { setOpen(false); buttonRef.current?.focus(); } };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => { document.removeEventListener("mousedown", onDown); document.removeEventListener("keydown", onKey); };
  }, [open, setOpen, wrapRef, buttonRef]);
}

const popStyle = (align) => ({
  position: "absolute", bottom: "calc(100% + 8px)", [align]: 0, zIndex: 20,
  background: "#fff", borderRadius: 16, border: "1px solid rgba(20,20,19,0.08)",
  boxShadow: "0 2px 6px rgba(20,20,19,0.05), 0 18px 40px rgba(20,20,19,0.12)",
  padding: 6, minWidth: 260, maxWidth: "calc(100vw - 32px)", fontFamily: SG,
});

/** A text button that opens a menu above it. `options` are {key, label, hint,
 *  group, disabled}; a change of `group` starts a small heading. */
function BarMenu({ ariaLabel, value, options, onChange, disabled, align = "right" }) {
  const [open, setOpen] = useState(false);
  const wrapRef = useRef(null);
  const buttonRef = useRef(null);
  const itemRefs = useRef([]);
  usePopover(open, setOpen, wrapRef, buttonRef);

  useEffect(() => {
    if (!open) return;
    const i = options.findIndex((o) => o.key === value && !o.disabled);
    const first = options.findIndex((o) => !o.disabled);
    itemRefs.current[i >= 0 ? i : first]?.focus();
  }, [open]); // focus only when it opens

  const move = (e) => {
    if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
    e.preventDefault();
    const live = options.map((o, i) => (o.disabled ? -1 : i)).filter((i) => i >= 0);
    const at = live.indexOf(itemRefs.current.indexOf(document.activeElement));
    const next = live[(at + (e.key === "ArrowDown" ? 1 : -1) + live.length) % live.length];
    itemRefs.current[next]?.focus();
  };

  const current = options.find((o) => o.key === value);
  let lastGroup = null;
  return (
    <div ref={wrapRef} style={{ position: "relative" }}>
      <button ref={buttonRef} type="button" className="chatbar-trigger" disabled={disabled}
        aria-haspopup="menu" aria-expanded={open} aria-label={`${ariaLabel}: ${current?.label ?? ""}`}
        onClick={() => setOpen((o) => !o)}
        style={{
          display: "flex", alignItems: "center", gap: 6, height: 34, padding: "0 10px", borderRadius: 10,
          border: "none", background: "transparent", color: BAR_INK_2, fontFamily: SG, fontSize: 14, fontWeight: 600,
          cursor: disabled ? "not-allowed" : "pointer", opacity: disabled ? 0.55 : 1, whiteSpace: "nowrap",
        }}>
        {current?.label}
        <Chevron />
      </button>
      {open && (
        <div role="menu" aria-label={ariaLabel} className="chatbar-pop" onKeyDown={move} style={popStyle(align)}>
          {options.map((o, i) => {
            const heading = o.group && o.group !== lastGroup ? o.group : null;
            lastGroup = o.group ?? lastGroup;
            const selected = o.key === value;
            return (
              <div key={o.key}>
                {heading && (
                  <div style={{ fontSize: 13, fontWeight: 800, color: BAR_INK, padding: i === 0 ? "6px 10px 4px" : "10px 10px 4px" }}>
                    {heading}
                  </div>
                )}
                <button ref={(el) => { itemRefs.current[i] = el; }} type="button" role="menuitemradio"
                  aria-checked={selected} disabled={o.disabled} className="chatbar-item"
                  onClick={() => { onChange(o.key); setOpen(false); buttonRef.current?.focus(); }}
                  style={{
                    display: "flex", alignItems: "center", gap: 10, width: "100%", textAlign: "left",
                    padding: "9px 10px", borderRadius: 11, border: "none", background: "transparent",
                    cursor: o.disabled ? "not-allowed" : "pointer", opacity: o.disabled ? 0.5 : 1, fontFamily: SG,
                  }}>
                  <span style={{ flex: 1, minWidth: 0 }}>
                    <span style={{ display: "block", fontSize: 14.5, fontWeight: o.group ? 500 : 650, color: BAR_INK }}>{o.label}</span>
                    {o.hint && <span style={{ display: "block", fontSize: 13, fontWeight: 500, color: BAR_MUTED, marginTop: 2, lineHeight: 1.4 }}>{o.hint}</span>}
                  </span>
                  <span style={{ width: 16, flexShrink: 0, color: "var(--chatbar-ring)", display: "flex" }}>
                    {selected && (
                      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.8"
                        strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"><polyline points="5 12.5 10 17 19 7" /></svg>
                    )}
                  </span>
                </button>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

function allowanceColor(left, limit, ink) {
  if (left === 0) return BAR_MUTED;
  return left <= Math.max(1, Math.round(limit * 0.25)) ? BAR_AMBER : ink;
}

/** The ring fills as the current mode's allowance is used; clicking it shows both. */
function UsageRing({ researchMode, chatUsed, researchUsed, ink }) {
  const [open, setOpen] = useState(false);
  const wrapRef = useRef(null);
  const buttonRef = useRef(null);
  usePopover(open, setOpen, wrapRef, buttonRef);

  const rows = [
    { key: "chat", name: "Chat messages", used: chatUsed, limit: LIMITS.chat },
    { key: "research", name: "Web research", used: researchUsed, limit: LIMITS.research },
  ].map((r) => ({ ...r, left: Math.max(0, r.limit - r.used) }));
  const now = rows[researchMode ? 1 : 0];
  const frac = Math.min(1, now.used / now.limit);
  const color = allowanceColor(now.left, now.limit, ink);
  const R = 8.5;
  const C = 2 * Math.PI * R;
  const label = `${now.left} of ${now.limit} ${researchMode ? "web searches" : "messages"} left`;

  return (
    <div ref={wrapRef} style={{ position: "relative", display: "flex" }}>
      <button ref={buttonRef} type="button" className="chatbar-trigger" aria-label={label} title={label}
        aria-expanded={open} onClick={() => setOpen((o) => !o)}
        style={{ width: 34, height: 34, borderRadius: 10, border: "none", background: "transparent",
          display: "grid", placeItems: "center", cursor: "pointer", padding: 0 }}>
        <svg width="22" height="22" viewBox="0 0 22 22" aria-hidden="true">
          <circle cx="11" cy="11" r={R} fill="none" stroke="rgba(20,20,19,0.12)" strokeWidth="2.6" />
          {frac > 0 && <circle cx="11" cy="11" r={R} fill="none" stroke={color} strokeWidth="2.6" strokeLinecap="round"
            strokeDasharray={C} strokeDashoffset={C * (1 - frac)} transform="rotate(-90 11 11)"
            style={{ transition: "stroke-dashoffset 0.5s cubic-bezier(0.22,1,0.36,1), stroke 0.3s" }} />}
        </svg>
      </button>
      {open && (
        <div role="dialog" aria-label="What you have left" className="chatbar-pop"
          style={{ ...popStyle("right"), padding: "14px 16px", minWidth: 250 }}>
          {rows.map((r) => (
            <div key={r.key} style={{ marginBottom: 12 }}>
              <div style={{ display: "flex", justifyContent: "space-between", gap: 12, fontSize: 14, fontWeight: 600, color: BAR_INK }}>
                <span>{r.name}</span>
                <span style={{ color: allowanceColor(r.left, r.limit, ink) === BAR_AMBER ? BAR_AMBER : BAR_INK_2 }}>
                  {r.left} of {r.limit} left
                </span>
              </div>
              <div style={{ height: 6, borderRadius: 99, background: "rgba(20,20,19,0.08)", marginTop: 7, overflow: "hidden" }}>
                <div style={{ height: "100%", width: `${(r.used / r.limit) * 100}%`, maxWidth: "100%", borderRadius: 99,
                  background: allowanceColor(r.left, r.limit, ink) }} />
              </div>
            </div>
          ))}
          <p style={{ margin: 0, fontSize: 13, fontWeight: 500, color: BAR_MUTED, lineHeight: 1.45 }}>
            These are the limits while Mentorable is in its demo.
          </p>
        </div>
      )}
    </div>
  );
}

export function InputBar({ onSend, busy, chatLimitReached, researchLimitReached, researchMode, onChangeMode, isMobile = false, chatUsed = 0, researchUsed = 0, chatModel, onChangeModel }) {
  const [value, setValue] = useState("");
  const taRef = useRef(null);
  const ink = useAgentInk();

  const autoResize = () => {
    const ta = taRef.current;
    if (!ta) return;
    ta.style.height = "auto";
    ta.style.height = Math.min(ta.scrollHeight, 180) + "px";
  };

  const limitReached = researchMode ? researchLimitReached : chatLimitReached;
  const disabled = busy || limitReached;

  const handleSend = () => {
    const sanitized = sanitizeChatInput(value);
    if (!sanitized || disabled || value.length > MAX_INPUT) return;
    onSend(sanitized);
    setValue("");
    if (taRef.current) taRef.current.style.height = "auto";
  };

  const canSend = value.trim() && !disabled && value.length <= MAX_INPUT;
  const nearLimit = value.length > MAX_INPUT * 0.85;
  const over = value.length > MAX_INPUT;

  const placeholder = limitReached
    ? (researchMode ? "No web research left" : "No messages left")
    : researchMode ? "Find scholarships, programs, internships" : "Ask about colleges, essays, your list";

  const modeOptions = [
    { key: "chat", label: "Chat", hint: "Talk it through with your advisor" },
    { key: "research", label: "Research",
      hint: researchLimitReached ? "None left" : "Searches the web for one message, then back to chat",
      disabled: researchLimitReached },
  ];
  const modelOptions = CHAT_MODELS.map((m) => ({ key: m.key, label: m.label, group: m.maker }));

  return (
    <div style={{ padding: isMobile ? "8px 12px 12px" : "10px 28px 20px", flexShrink: 0, "--chatbar-ring": ink.ring }}>
      <style>{CHATBAR_CSS}</style>
      <div className="chatbar" style={{
        background: "#fff", borderRadius: 26,
        border: `1px solid ${over ? "#ef4444" : "rgba(20,20,19,0.1)"}`,
        boxShadow: "0 1px 2px rgba(20,20,19,0.04), 0 10px 30px rgba(20,20,19,0.06)",
        padding: isMobile ? "6px 6px 6px 18px" : "8px 8px 8px 24px",
        display: "flex", alignItems: "flex-end", gap: 10,
      }}>
        <textarea
          ref={taRef}
          value={value}
          onChange={(e) => { if (e.target.value.length <= MAX_INPUT + 50) setValue(e.target.value); autoResize(); }}
          onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); handleSend(); } }}
          placeholder={placeholder}
          aria-label={researchMode ? "Research request" : "Message your advisor"}
          rows={1}
          style={{ flex: 1, border: "none", background: "transparent", resize: "none", fontFamily: SG, fontSize: 17,
            fontWeight: 500, color: NAVY, lineHeight: 1.55, padding: "9px 0", outline: "none", maxHeight: 180, minHeight: 26 }}
        />
        <button type="button" className="chatbar-send" onClick={handleSend} disabled={!canSend}
          aria-label={researchMode ? "Search" : "Send"}
          style={{
            width: 44, height: 44, borderRadius: "50%", border: "none", flexShrink: 0,
            background: canSend ? ink.button.bg : "#ecebe7",
            display: "grid", placeItems: "center", cursor: canSend ? "pointer" : "not-allowed",
          }}>
          <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke={canSend ? ink.button.fg : "#8a877f"}
            strokeWidth="2.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <path d="M12 19V5" /><path d="M5 12l7-7 7 7" />
          </svg>
        </button>
      </div>

      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 8, marginTop: 6, padding: "0 4px 0 10px" }}>
        <span style={{ fontFamily: SG, fontSize: 13, fontWeight: 500, minWidth: 0,
          color: nearLimit ? (over ? "#dc2626" : BAR_AMBER) : BAR_MUTED,
          overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" }}>
          {nearLimit ? `${value.length} / ${MAX_INPUT} characters` : isMobile ? "" : "Your advisor can make mistakes. Check what matters."}
        </span>
        <div style={{ display: "flex", alignItems: "center", gap: 2, flexShrink: 0 }}>
          {!researchMode && onChangeModel && (
            <BarMenu ariaLabel="Model" value={chatModel} options={modelOptions} onChange={onChangeModel} disabled={busy} />
          )}
          <BarMenu ariaLabel="Mode" value={researchMode ? "research" : "chat"} options={modeOptions}
            onChange={onChangeMode} disabled={busy} />
          <UsageRing researchMode={researchMode} chatUsed={chatUsed} researchUsed={researchUsed} ink={ink.ring} />
        </div>
      </div>
    </div>
  );
}

// ─── WelcomeScreen ────────────────────────────────────────────────────────────

function WelcomeScreen({ onSend, userName, isMobile = false }) {
  const hour = new Date().getHours();
  const timeOfDay = hour < 12 ? "morning" : hour < 18 ? "afternoon" : "evening";
  const firstName = userName?.split(" ")[0];
  const { accent } = useTheme();
  // Matches the Portfolio/College List page titles: darkened just enough to
  // stay readable with a light accent like amber or sky. #faf9f5 is this
  // page's actual background (html, body in index.css), not those pages' BG.
  const titleColor = readableOn(accent, "#faf9f5", 3);

  return (
    <div style={{ flex: 1, display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center", padding: "32px 32px 24px" }}>

      {/* Wordmark */}
      <motion.div
        initial={{ opacity: 0, y: -8 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ duration: 0.4, ease: [0.22, 1, 0.36, 1] }}
        style={{ marginBottom: 28, display: "flex", flexDirection: "column", alignItems: "center", gap: 10 }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: 7 }}>
          <span style={{ fontFamily: JK, fontWeight: 700, fontSize: 22, color: NAVY, letterSpacing: "-0.04em" }}>
            mentorable
          </span>
          <motion.span
            animate={{ boxShadow: [`0 0 6px ${accent}80`, `0 0 12px ${accent}`, `0 0 6px ${accent}80`] }}
            transition={{ duration: 2.4, repeat: Infinity, ease: "easeInOut" }}
            style={{ width: 7, height: 7, borderRadius: "50%", background: accent, display: "inline-block", marginBottom: 2 }}
          />
        </div>
        <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
          <div style={{ width: 28, height: 1, background: "#e6dfd8" }} />
          <span style={{ fontFamily: SG, fontSize: 10, fontWeight: 700, letterSpacing: "0.1em", color: "#6a6760" }}>Your AI Mentor</span>
          <div style={{ width: 28, height: 1, background: "#e6dfd8" }} />
        </div>
      </motion.div>

      {/* Greeting */}
      <motion.div
        initial={{ opacity: 0, y: 6 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ duration: 0.38, delay: 0.06, ease: [0.22, 1, 0.36, 1] }}
        style={{ textAlign: "center", marginBottom: 32 }}
      >
        <h2 style={{ fontFamily: "'Outfit', 'Raleway', sans-serif", fontWeight: 800, fontSize: isMobile ? "2.1rem" : "2.5rem",
          color: titleColor, letterSpacing: "-0.03em", marginBottom: 14, lineHeight: 1.1 }}>
          Good {timeOfDay}{firstName ? `, ${firstName}` : ""}.
        </h2>
        <p style={{ fontFamily: SG, fontSize: 19, color: "#494742", fontWeight: 500, maxWidth: 460, lineHeight: 1.65 }}>
          What's on your mind? Ask about your applications, your agents, or anything you're working through.
        </p>
      </motion.div>

      {/* Prompt starters */}
      <motion.div
        initial={{ opacity: 0, y: 8 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ duration: 0.38, delay: 0.12, ease: [0.22, 1, 0.36, 1] }}
        style={{ display: "grid", gridTemplateColumns: isMobile ? "1fr" : "1fr 1fr", gap: 10, width: "100%", maxWidth: 620 }}
      >
        {SUGGESTIONS.map((s, i) => (
          <motion.button
            key={i}
            onClick={() => onSend(s.label)}
            initial={{ opacity: 0, y: 8 }}
            animate={{ opacity: 1, y: 0 }}
            transition={{ duration: 0.28, delay: 0.18 + i * 0.06 }}
            whileHover={{ y: -2, boxShadow: `0 4px 20px ${accent}14` }}
            whileTap={{ scale: 0.97 }}
            style={{
              background: "#fff", border: "1.5px solid #e8edf2",
              borderRadius: 16, padding: "20px 22px",
              textAlign: "left", cursor: "pointer",
              boxShadow: "0 1px 4px rgba(15,23,42,0.05)",
              transition: "border-color 0.15s",
            }}
            onMouseEnter={(e) => { e.currentTarget.style.borderColor = `${accent}55`; }}
            onMouseLeave={(e) => { e.currentTarget.style.borderColor = "#e6dfd8"; }}
          >
            <span style={{ fontFamily: SG, fontSize: 17, color: "#334155", fontWeight: 600, lineHeight: 1.5 }}>
              {s.label}
            </span>
          </motion.button>
        ))}
      </motion.div>
    </div>
  );
}

// ─── RenameInput ──────────────────────────────────────────────────────────────

function RenameInput({ initial, onSave, onCancel }) {
  const [val, setVal] = useState(initial);
  const { accent } = useTheme();
  const inputRef = useRef(null);
  useEffect(() => { inputRef.current?.focus(); inputRef.current?.select(); }, []);
  return (
    <form onSubmit={(e) => { e.preventDefault(); if (val.trim()) onSave(val.trim()); }} style={{ display: "flex", gap: 4, width: "100%" }}>
      <input
        ref={inputRef} value={val}
        onChange={(e) => setVal(e.target.value)}
        onKeyDown={(e) => { if (e.key === "Escape") onCancel(); }}
        onBlur={onCancel}
        style={{ flex: 1, fontFamily: SG, fontSize: 12, fontWeight: 600, color: NAVY, border: "1.5px solid rgba(var(--accent-rgb),0.31)", borderRadius: 5, padding: "2px 7px", outline: "none", background: "#fff" }}
      />
      <button type="submit" onMouseDown={(e) => e.preventDefault()} style={{ padding: "2px 6px", borderRadius: 5, border: "none", background: "rgba(var(--accent-rgb),0.08)", cursor: "pointer" }}>
        <IconCheck size={11} color={accent} />
      </button>
    </form>
  );
}

// ─── HistoryPanel ─────────────────────────────────────────────────────────────

function HistoryPanel({ sessions, activeChatId, onSelectChat, onNewChat, onDeleteChat, onRenameChat, fullWidth = false }) {
  const grouped = groupChatsByDate(sessions);
  const ORDER   = ["Today", "Yesterday", "This Week", "This Month", "Older"];
  const [renamingId, setRenamingId] = useState(null);

  const ChatItem = ({ session }) => {
    const isActive   = session.id === activeChatId;
    const [hovered, setHovered] = useState(false);
    const isRenaming = renamingId === session.id;
    const title = sessionTitle(session);
    const hasResearch = session.messages?.some((m) => m.type === "research");

    return (
      <div
        onClick={() => !isRenaming && onSelectChat(session.id)}
        onMouseEnter={() => setHovered(true)}
        onMouseLeave={() => setHovered(false)}
        style={{
          position: "relative", padding: "7px 10px", borderRadius: 8,
          cursor: isRenaming ? "default" : "pointer",
          display: "flex", alignItems: "center", gap: 8,
          background: isActive ? "#fff" : hovered ? "#F5F5F5" : "transparent",
          borderLeft: isActive ? "2px solid var(--accent)" : "2px solid transparent",
          marginBottom: 1, transition: "background 0.12s",
        }}
      >
        <div style={{ flex: 1, minWidth: 0 }}>
          {isRenaming ? (
            <RenameInput
              initial={title}
              onSave={(t) => { onRenameChat(session.id, t); setRenamingId(null); }}
              onCancel={() => setRenamingId(null)}
            />
          ) : (
            <>
              <div style={{ display: "flex", alignItems: "center", gap: 5, minWidth: 0 }}>
                {hasResearch && <span style={{ flexShrink: 0, display: "flex" }}><IconSearch size={10} color="var(--accent)" /></span>}
                <p style={{ fontFamily: SG, fontSize: 12.5, fontWeight: isActive ? 700 : 500, color: isActive ? NAVY : "#3d3d3a", overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap", lineHeight: 1.4 }}>
                  {title}
                </p>
              </div>
              <p style={{ fontFamily: SG, fontSize: 10.5, color: "#6a6760", marginTop: 1, display: "flex", alignItems: "center", gap: 6 }}>
                {timeAgo(session.updated_at)}
              </p>
            </>
          )}
        </div>
        {hovered && !isRenaming && (
          <div style={{ display: "flex", gap: 2, flexShrink: 0 }}>
            <button onClick={(e) => { e.stopPropagation(); setRenamingId(session.id); }}
              style={{ padding: "3px 5px", borderRadius: 5, border: "none", background: "#f5f0e8", cursor: "pointer" }} title="Rename">
              <IconEdit size={12} color="#494742" />
            </button>
            <button onClick={(e) => { e.stopPropagation(); onDeleteChat(session.id); }}
              style={{ padding: "3px 5px", borderRadius: 5, border: "none", background: "#fef2f2", cursor: "pointer" }} title="Delete">
              <IconTrash size={12} color="#ef4444" />
            </button>
          </div>
        )}
      </div>
    );
  };

  return (
    <div style={{
      width: fullWidth ? "100%" : HISTORY_W, height: "100%", flexShrink: 0,
      background: "#fff",
      borderLeft: fullWidth ? "none" : "1.5px solid #e2e8f0",
      display: "flex", flexDirection: "column", overflow: "hidden",
      flex: fullWidth ? 1 : undefined,
    }}>
      {/* Header */}
      <div style={{ padding: "16px 14px 12px", borderBottom: "1px solid #e8edf2", flexShrink: 0 }}>
        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", marginBottom: 10 }}>
          <span style={{ fontFamily: JK, fontWeight: 700, fontSize: 12.5, color: NAVY, letterSpacing: "-0.01em" }}>
            Conversations
          </span>
          <span style={{ fontFamily: SG, fontSize: 10.5, color: "#6a6760" }}>
            {sessions.length > 0 ? `${sessions.length}` : ""}
          </span>
        </div>
        <button
          onClick={onNewChat}
          style={{
            width: "100%", padding: "8px 12px", borderRadius: 8,
            border: `1.5px solid #e2e8f0`, background: "#fff",
            display: "flex", alignItems: "center", gap: 6,
            fontFamily: SG, fontWeight: 600, fontSize: 12.5, color: "#3d3d3a",
            cursor: "pointer", transition: "border-color 0.15s, background 0.15s",
          }}
          onMouseEnter={(e) => { e.currentTarget.style.borderColor = "rgba(var(--accent-rgb),0.31)"; e.currentTarget.style.background = "#fff"; }}
          onMouseLeave={(e) => { e.currentTarget.style.borderColor = "#e6dfd8"; }}
        >
          <IconPlus size={13} color="#3d3d3a" /> New conversation
        </button>
      </div>

      {/* List */}
      <div style={{ flex: 1, overflowY: "auto", padding: "10px 8px" }}>
        {ORDER.map((group) =>
          grouped[group]?.length > 0 ? (
            <div key={group} style={{ marginBottom: 14 }}>
              <p style={{ fontFamily: SG, fontSize: 10, fontWeight: 700, letterSpacing: "0.08em", color: "#b0bac6", padding: "3px 4px 5px", marginBottom: 2 }}>
                {group}
              </p>
              {grouped[group].map((s) => <ChatItem key={s.id} session={s} />)}
            </div>
          ) : null
        )}
        {sessions.length === 0 && (
          <p style={{ fontFamily: SG, fontSize: 12, color: "#7a7f88", textAlign: "center", marginTop: 32, padding: "0 12px", lineHeight: 1.6 }}>
            No conversations yet.
          </p>
        )}
      </div>
    </div>
  );
}

// ─── ChatMain ─────────────────────────────────────────────────────────────────

function ChatMain({ activeChatId, messages, busy, onSend, userName, error, onOpenHistory, chatUsed = 0, researchUsed = 0, researchMode, onChangeMode, isMobile = false, chatModel, onChangeModel, onPatchMessage, onRecordDeleted }) {
  // Bound to the conversation on show as each message is drawn, so a card
  // that answers after the student has moved on saves to its own chat.
  const sessionId = activeChatId;
  const onPatch = (msgId, patch) => onPatchMessage?.(sessionId, msgId, patch);
  const bottomRef = useRef(null);
  const isNew = activeChatId === null;

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages]);

  return (
    <div style={{ flex: 1, display: "flex", flexDirection: "column", minWidth: 0, background: "#F5F5F5", overflow: "hidden", backgroundImage: "radial-gradient(circle, rgba(var(--accent-rgb),0.05) 1px, transparent 1px)", backgroundSize: "32px 32px", position: "relative" }}>


      {/* Top bar */}
      <div style={{
        height: 54, flexShrink: 0, paddingLeft: 24, paddingRight: 16,
        background: "rgba(248,250,255,0.92)",
        backdropFilter: "blur(20px)", WebkitBackdropFilter: "blur(20px)",
        borderBottom: "1px solid rgba(var(--accent-rgb),0.1)",
        boxShadow: "0 1px 0 0 rgba(var(--accent-rgb),0.05), 0 4px 24px rgba(var(--accent-rgb),0.03)",
        display: "flex", alignItems: "center", gap: 10, zIndex: 5,
      }}>
        <AgentAvatar size={28} />
        <div>
          <span style={{ fontFamily: JK, fontWeight: 700, fontSize: 14, color: NAVY, letterSpacing: "-0.03em" }}>
            Mentorable Chat
          </span>
        </div>
        <div style={{ marginLeft: "auto", display: "flex", alignItems: "center", gap: 8 }}>
          {onOpenHistory && (
            <button
              onClick={onOpenHistory}
              style={{
                marginLeft: 4, width: 34, height: 34, borderRadius: 8,
                border: "1.5px solid #e2e8f0", background: "transparent",
                display: "flex", alignItems: "center", justifyContent: "center",
                cursor: "pointer",
              }}
              title="Chat history"
            >
              <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="#494742" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
                <path d="M3 3v5h5"/>
                <path d="M3.05 13A9 9 0 1 0 6 5.3L3 8"/>
                <path d="M12 7v5l4 2"/>
              </svg>
            </button>
          )}
        </div>
      </div>

      {/* Messages */}
      <div style={{ flex: 1, overflowY: "auto", padding: isNew ? (isMobile ? "0 0 110px" : "0 0 130px") : isMobile ? "16px 14px 110px" : "28px 28px 130px", position: "relative", zIndex: 1 }}>
        {isNew ? (
          <WelcomeScreen onSend={onSend} userName={userName} isMobile={isMobile} />
        ) : (
          <>
            <AnimatePresence initial={false}>
              {messages.map((msg) => (
                <Message key={msg.id} msg={msg} isMobile={isMobile} onPatch={onPatch} onDeleted={onRecordDeleted} />
              ))}
            </AnimatePresence>
            {error && (
              <motion.div
                initial={{ opacity: 0 }} animate={{ opacity: 1 }}
                style={{ display: "flex", gap: 11, marginBottom: 20, paddingRight: isMobile ? 24 : 80, alignItems: "flex-start" }}
              >
                <AgentAvatar size={30} />
                <div style={{ background: "#fef2f2", borderRadius: "3px 16px 16px 16px", padding: "12px 16px", border: "1px solid #fecaca", maxWidth: 500 }}>
                  <p style={{ fontFamily: SG, fontSize: 13, color: "#dc2626", margin: 0, lineHeight: 1.55 }}>{error}</p>
                </div>
              </motion.div>
            )}
            <div ref={bottomRef} style={{ height: 24 }} />
          </>
        )}
      </div>

      {/* Bottom input area — floats over the message list with a fade above it
          so scrolled content softens into it instead of hitting a hard edge */}
      <div style={{ position: "absolute", left: 0, right: 0, bottom: 0, zIndex: 10 }}>
        <div style={{ height: 48, background: "linear-gradient(to bottom, rgba(245,245,245,0), rgba(245,245,245,0.94) 70%, #F5F5F5)", pointerEvents: "none" }} />
        <div style={{ background: "#F5F5F5" }}>
          <InputBar
            onSend={onSend}
            busy={busy}
            chatLimitReached={chatUsed >= LIMITS.chat}
            researchLimitReached={researchUsed >= LIMITS.research}
            researchMode={researchMode}
            onChangeMode={onChangeMode}
            isMobile={isMobile}
            chatUsed={chatUsed}
            researchUsed={researchUsed}
            chatModel={chatModel}
            onChangeModel={onChangeModel}
          />
        </div>
      </div>
    </div>
  );
}

// ─── ChatPage ─────────────────────────────────────────────────────────────────

// Persists just the display name across hard refreshes (the in-memory cache in
// lib/cache.js resets on reload) so the welcome greeting never has to show
// "Good morning." without a name while the profile re-fetches.
const NAME_STORAGE_KEY = "mentorable_display_name";
function getStoredName() {
  try { return localStorage.getItem(NAME_STORAGE_KEY) || ""; } catch { return ""; }
}
function storeName(name) {
  try { if (name) localStorage.setItem(NAME_STORAGE_KEY, name); } catch { /* ignore */ }
}

export default function ChatPage({ navigate }) {
  const [user, setUser]               = useState(null);
  const [profile, setProfile]         = useState(() => getCache(`profile:${getKnownUserId()}`) || null);
  const [displayName, setDisplayName] = useState(() => getCache(`profile:${getKnownUserId()}`)?.full_name || getStoredName());
  const [recentResearch, setRecentResearch]   = useState(() => getCache(`recent_research:${getKnownUserId()}`) || []);
  const [sessions, setSessions]       = useState(() => getCache(`chat_sessions:${getKnownUserId()}`) || []);
  const [chatModel, setChatModel]     = useState(loadChatModel);
  const [activeChatId, setActiveChatId] = useState(() => getActiveChat(getKnownUserId()));
  const [messages, setMessages]       = useState([]);
  const [streaming, setStreaming]     = useState(false);
  const [chatError, setChatError]     = useState(null);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [historyCollapsed, setHistoryCollapsed] = useState(false); // desktop-only collapse
  const [chatUsed, setChatUsed]       = useState(0);
  const [researchUsed, setResearchUsed] = useState(0);
  const [researchMode, setResearchMode] = useState(false);
  const [researching, setResearching] = useState(false);
  const [limitModal, setLimitModal]   = useState(null);
  const [recordToast, setRecordToast] = useState(null);   // { verb, title, where }
  const recordToastTimer = useRef(null);
  // The conversation on show, for card saves that land after a switch.
  const activeChatRef = useRef(activeChatId);
  activeChatRef.current = activeChatId;
  // Every card change saved this visit, by conversation and message, so a
  // reply saved later (from a list made before the change) keeps it.
  const cardPatches = useRef(new Map());
  const isMobile = useIsMobile();

  const skipHydrationRef = useRef(false);

  useEffect(() => {
    supabase.auth.getUser().then(async ({ data }) => {
      if (!data?.user) { navigate("/auth"); return; }
      const uid = data.user.id;
      setUser(data.user);
      setKnownUserId(uid);

      const [sessionsRes, profileRes, researchRes] = await Promise.all([
        supabase.from("chat_sessions").select("id, title, messages, created_at, updated_at")
          .eq("user_id", uid).order("updated_at", { ascending: false }),
        supabase.from("profiles").select("*").eq("id", uid).single(),
        supabase.from("research_sessions")
          .select("query")
          .eq("user_id", uid)
          .order("created_at", { ascending: false })
          .limit(10),
      ]);

      if (sessionsRes.data)  { setSessions(sessionsRes.data); setCache(`chat_sessions:${uid}`, sessionsRes.data); }
      if (profileRes.data)   { setProfile(profileRes.data);   setCache(`profile:${uid}`, profileRes.data); if (profileRes.data.full_name) { setDisplayName(profileRes.data.full_name); storeName(profileRes.data.full_name); } }
      if (researchRes.data) {
        const queries = researchRes.data.map(r => r.query).filter(Boolean);
        setRecentResearch(queries);       setCache(`recent_research:${uid}`, queries);
      }

      // Load lifetime usage
      fetchUsage(supabase).then((u) => { setChatUsed(u.chat_messages_used); setResearchUsed(u.research_queries_used); });
    });
  }, []);

  useEffect(() => {
    if (!activeChatId) { setMessages([]); setChatError(null); return; }
    if (skipHydrationRef.current) return;
    const session = sessions.find((s) => s.id === activeChatId);
    setMessages(session?.messages || []);
    setChatError(null);
  }, [activeChatId, sessions]);

  // Remember which chat was open so returning to this page reopens it.
  useEffect(() => { if (user) setActiveChat(user.id, activeChatId); }, [user, activeChatId]);

  // Resume a reply that was still generating when the user navigated away. The
  // background stream keeps running and saves to chat_sessions on its own; here
  // we just show the in-progress state and poll until the assistant reply lands.
  const resumeCheckedRef = useRef(false);
  useEffect(() => {
    if (!user || resumeCheckedRef.current) return;
    if (!sessions.length || !activeChatId) return;
    resumeCheckedRef.current = true;
    if (!isChatGenerating(user.id, activeChatId)) return;

    const session = sessions.find((s) => s.id === activeChatId);
    const base = session?.messages || [];
    const last = base[base.length - 1];
    if (last && last.role !== "user") { clearChatGenerating(user.id, activeChatId); return; }

    skipHydrationRef.current = true;
    setStreaming(true);
    setMessages([...base, { id: "m_resume", role: "ai", content: "", streaming: true, time: "", created_at: new Date().toISOString() }]);

    const started = Date.now();
    const poll = setInterval(async () => {
      const { data } = await supabase.from("chat_sessions")
        .select("messages").eq("id", activeChatId).single();
      const msgs = data?.messages || [];
      const lastMsg = msgs[msgs.length - 1];
      if ((lastMsg && lastMsg.role !== "user") || Date.now() - started > 90_000) {
        clearInterval(poll);
        clearChatGenerating(user.id, activeChatId);
        skipHydrationRef.current = false;
        setStreaming(false);
        if (msgs.length) setMessages(msgs);  // drop the resume placeholder
        refreshSessions(user.id);
      }
    }, 1500);
    return () => clearInterval(poll);
  }, [user, sessions, activeChatId]);

  const refreshSessions = useCallback(async (userId) => {
    const { data } = await supabase.from("chat_sessions")
      .select("id, title, messages, created_at, updated_at")
      .eq("user_id", userId).order("updated_at", { ascending: false });
    if (data) { setSessions(data); setCache(`chat_sessions:${userId}`, data); }
  }, []);

  const withCardPatches = useCallback((sessionId, list) => list.map((m) => {
    const patch = cardPatches.current.get(`${sessionId}|${m.id}`);
    return patch ? { ...m, ...patch } : m;
  }), []);

  const showRecordToast = useCallback((toast) => {
    setRecordToast(toast);
    if (recordToastTimer.current) clearTimeout(recordToastTimer.current);
    recordToastTimer.current = setTimeout(() => setRecordToast(null), 5000);
  }, []);

  // A card under a reply changed (an offer started or declined, a run ended,
  // a delete confirmed): shown here if that chat is still open, kept in the
  // sessions list, and saved onto that conversation's row.
  const handlePatchMessage = useCallback((sessionId, msgId, patch) => {
    if (!sessionId || !msgId) return;
    const key = `${sessionId}|${msgId}`;
    cardPatches.current.set(key, { ...cardPatches.current.get(key), ...patch });
    const apply = (list) => list.map((m) => (m.id === msgId ? { ...m, ...patch } : m));
    if (activeChatRef.current === sessionId) setMessages(apply);
    setSessions((prev) => {
      const row = prev.find((x) => x.id === sessionId);
      if (!row?.messages?.some((m) => m.id === msgId)) return prev;
      const next = prev.map((x) => (x.id === sessionId ? { ...x, messages: apply(x.messages) } : x));
      if (user?.id) setCache(`chat_sessions:${user.id}`, next);
      return next;
    });
    saveMessagePatch(sessionId, msgId, patch);
  }, [user]);

  const handleRecordDeleted = useCallback((offer) => {
    showRecordToast({ verb: "Removed", title: offer.title, where: "portfolio" });
  }, [showRecordToast]);

  const handleNewChat    = () => { setActiveChatId(null); setMessages([]); setChatError(null); };
  const handleSelectChat = (id) => { const s = sessions.find((s) => s.id === id); setActiveChatId(id); setMessages(s?.messages || []); setChatError(null); };
  const handleDeleteChat = async (id) => {
    await supabase.from("chat_sessions").delete().eq("id", id);
    setSessions((prev) => prev.filter((s) => s.id !== id));
    if (activeChatId === id) { setActiveChatId(null); setMessages([]); }
  };
  const handleRenameChat = async (id, newTitle) => {
    await supabase.from("chat_sessions").update({ title: newTitle }).eq("id", id);
    setSessions((prev) => prev.map((s) => s.id === id ? { ...s, title: newTitle } : s));
  };

  const handleSend = useCallback(async (text) => {
    if (!user || streaming) return;
    setChatError(null);

    const now = new Date().toISOString();
    const userMsg   = { id: `m_${Date.now()}`,     role: "user", content: text,  time: formatTime(now), created_at: now };
    const aiMsgId   = `m_${Date.now() + 1}`;
    const aiMsgBase = { id: aiMsgId, role: "ai", content: "", streaming: true, time: formatTime(now), created_at: now, model: chatModel };
    let agentRun = null;   // set when the advisor hands this reply to an agent (Beaker, Talon, Quill or Poise)
    let deleteOffers = []; // the deletes the advisor asked about in this reply

    let sessionId = activeChatId;
    let historyBeforeSend;

    if (!sessionId) {
      const { data: newSession, error } = await supabase.from("chat_sessions")
        .insert({ user_id: user.id, messages: [userMsg], updated_at: new Date().toISOString() })
        .select().single();
      if (error || !newSession) { setChatError("Failed to start a new chat. Please try again."); return; }
      sessionId = newSession.id;
      skipHydrationRef.current = true;
      setActiveChatId(sessionId);
      setSessions((prev) => [newSession, ...prev]);
      historyBeforeSend = [userMsg];
    } else {
      historyBeforeSend = [...messages, userMsg];
    }

      const withUser = [...historyBeforeSend.filter((m) => m.id !== aiMsgId)];
    setMessages([...withUser, aiMsgBase]);
    setStreaming(true);
    markChatGenerating(user.id, sessionId);  // survives navigation away mid-reply

    try {
      await streamChatResponse({
        history: withUser,
        sessionId,
        model: chatModel,
        onChunk: (chunk) => {
          setMessages((prev) => {
            const idx = prev.findIndex((m) => m.id === aiMsgId);
            if (idx === -1) return prev;
            const updated = [...prev];
            updated[idx] = { ...updated[idx], content: updated[idx].content + chunk };
            return updated;
          });
        },
        onEvent: (evt) => {
          // An agent the advisor offered or handed work to: the offer, its
          // checklist, its screen and how it ended ride on this reply, and are
          // saved with it.
          const run = foldAgentEvent(agentRun, evt);
          if (run) {
            agentRun = run;
            setMessages((prev) => prev.map((m) => (m.id === aiMsgId ? { ...m, agentRun: run } : m)));
            return;
          }
          // A delete the advisor asked about: nothing is deleted until the
          // student taps Delete on its card.
          const offer = deleteOfferFrom(evt);
          if (offer) {
            if (!deleteOffers.some((o) => o.kind === offer.kind && o.id === offer.id)) deleteOffers = [...deleteOffers, offer];
            const offers = deleteOffers;
            setMessages((prev) => prev.map((m) => (m.id === aiMsgId ? { ...m, deleteOffers: offers } : m)));
            return;
          }
          // The agent edits the same record the Portfolio page shows, so every
          // write it makes is confirmed here rather than only in its own prose.
          if (evt.event === "portfolio_changed" && evt.item?.title) {
            showRecordToast({ verb: evt.verb || "Updated", title: evt.item.title, where: "portfolio" });
          }
        },
        onDone: async (fullText) => {
          const aiMsgFinal  = { ...aiMsgBase, content: fullText, streaming: false, ...(agentRun ? { agentRun } : {}),
            ...(deleteOffers.length ? { deleteOffers } : {}) };
          const finalMessages = [...withCardPatches(sessionId, withUser), aiMsgFinal];
          setMessages(finalMessages);
          setStreaming(false);
          const { error: saveError } = await supabase.from("chat_sessions").update({
            messages: finalMessages, updated_at: new Date().toISOString(),
          }).eq("id", sessionId);
          if (saveError) console.error("[Chat] failed to save messages:", saveError.message);
          clearChatGenerating(user.id, sessionId);
          await refreshSessions(user.id);
          skipHydrationRef.current = false;
        },
      });
    } catch (err) {
      skipHydrationRef.current = false;
      clearChatGenerating(user.id, sessionId);
      setMessages((prev) => prev.filter((m) => m.id !== aiMsgId));
      setStreaming(false);
      if (err?.message?.includes('LIMIT_REACHED') || err?.message?.includes('429')) {
        setLimitModal("chat");
        setChatUsed(LIMITS.chat);
      } else {
        setChatError("The agent couldn't respond right now. Please try again.");
      }
      await supabase.from("chat_sessions").update({
        messages: withCardPatches(sessionId, withUser), updated_at: new Date().toISOString(),
      }).eq("id", sessionId);
    }
  }, [user, activeChatId, messages, sessions, streaming, refreshSessions, chatModel, withCardPatches, showRecordToast]);

  const handleResearchSend = useCallback(async (text) => {
    if (!user || streaming || researching) return;
    setResearchMode(false); // single-shot: revert the toggle the moment it's used
    setChatError(null);

    const now = new Date().toISOString();
    const userMsg = { id: `m_${Date.now()}`, role: "user", content: text, time: formatTime(now), created_at: now };
    const researchMsgId = `m_${Date.now() + 1}`;
    const researchingMsg = { id: researchMsgId, role: "ai", type: "research", researching: true, time: formatTime(now), created_at: now };

    let sessionId = activeChatId;
    let historyBeforeSend;

    if (!sessionId) {
      const { data: newSession, error } = await supabase.from("chat_sessions")
        .insert({ user_id: user.id, messages: [userMsg], updated_at: new Date().toISOString() })
        .select().single();
      if (error || !newSession) { setChatError("Failed to start a new chat. Please try again."); return; }
      sessionId = newSession.id;
      skipHydrationRef.current = true;
      setActiveChatId(sessionId);
      setSessions((prev) => [newSession, ...prev]);
      historyBeforeSend = [userMsg];
    } else {
      historyBeforeSend = [...messages, userMsg];
    }

    setMessages([...historyBeforeSend, researchingMsg]);
    setResearching(true);

    try {
      const { results, sources } = await runResearch(text);
      const finalMsg = {
        id: researchMsgId, role: "ai", type: "research",
        content: summarizeResearchForHistory(text, results),
        results, sources,
        time: formatTime(now), created_at: now,
      };
      const finalMessages = [...withCardPatches(sessionId, historyBeforeSend), finalMsg];
      setMessages(finalMessages);
      const { error: saveError } = await supabase.from("chat_sessions").update({
        messages: finalMessages, updated_at: new Date().toISOString(),
      }).eq("id", sessionId);
      if (saveError) console.error("[Research] failed to save messages:", saveError.message);
      setResearchUsed((n) => n + 1);
      await refreshSessions(user.id);
      skipHydrationRef.current = false;
    } catch (err) {
      skipHydrationRef.current = false;
      setMessages((prev) => prev.filter((m) => m.id !== researchMsgId));
      if (err instanceof ResearchLimitError) {
        setLimitModal("research");
        setResearchUsed(LIMITS.research);
        await supabase.from("chat_sessions").update({
          messages: withCardPatches(sessionId, historyBeforeSend), updated_at: new Date().toISOString(),
        }).eq("id", sessionId);
      } else {
        setChatError("Research couldn't complete right now. Please try again.");
        await supabase.from("chat_sessions").update({
          messages: withCardPatches(sessionId, historyBeforeSend), updated_at: new Date().toISOString(),
        }).eq("id", sessionId);
      }
    } finally {
      setResearching(false);
    }
  }, [user, activeChatId, messages, sessions, streaming, researching, refreshSessions, withCardPatches]);

  const handleUnifiedSend = (text) => (researchMode ? handleResearchSend(text) : handleSend(text));

  const historyPanel = (
    <HistoryPanel
      sessions={sessions}
      activeChatId={activeChatId}
      onSelectChat={(id) => { handleSelectChat(id); setHistoryOpen(false); }}
      onNewChat={() => { handleNewChat(); setHistoryOpen(false); }}
      onDeleteChat={handleDeleteChat}
      onRenameChat={handleRenameChat}
      fullWidth={isMobile}
    />
  );

  return (
    <>
      <style>{`
        * { box-sizing: border-box; }
        ::-webkit-scrollbar { width: 4px; }
        ::-webkit-scrollbar-track { background: transparent; }
        ::-webkit-scrollbar-thumb { background: rgba(var(--accent-rgb),0.15); border-radius: 99px; }
        ${STREAMING_CSS}
        @keyframes recordToastIn { from { opacity: 0; transform: translateY(8px); } to { opacity: 1; transform: translateY(0); } }
        @keyframes spinner-rotate { to { transform: rotate(360deg); } }
      `}</style>

      {recordToast && (
        <div
          style={{
            position: "fixed",
            bottom: isMobile ? "calc(72px + env(safe-area-inset-bottom, 0px))" : 24,
            right: isMobile ? 12 : 24,
            zIndex: 1000,
            display: "flex",
            alignItems: "center",
            gap: 10,
            maxWidth: isMobile ? "calc(100vw - 24px)" : 340,
            padding: "12px 16px",
            background: "var(--accent)",
            color: "#fff",
            borderRadius: 12,
            boxShadow: "0 8px 24px rgba(var(--accent-rgb),0.32)",
            fontFamily: "'Outfit', 'Raleway', sans-serif",
            fontSize: 14,
            animation: "recordToastIn 0.25s ease",
          }}
        >
          <span style={{ fontSize: 16 }}>✓</span>
          <span>
            {recordToast.verb} <strong>{recordToast.title}</strong> in your Portfolio
          </span>
        </div>
      )}

      <div
        data-sidebar-offset
        style={{
          marginLeft: isMobile ? 0 : SIDEBAR_WIDTH,
          height: "100dvh",
          display: "flex",
          overflow: "hidden",
          // Keep the input bar clear of the fixed 60px MobileNav.
          paddingBottom: isMobile ? "calc(60px + env(safe-area-inset-bottom, 0px))" : 0,
        }}
      >
        <ChatMain
          activeChatId={activeChatId}
          messages={messages}
          busy={streaming || researching}
          onSend={handleUnifiedSend}
          userName={displayName || profile?.full_name || ""}
          error={chatError}
          onOpenHistory={isMobile ? () => setHistoryOpen(true) : () => setHistoryCollapsed((v) => !v)}
          chatUsed={chatUsed}
          researchUsed={researchUsed}
          researchMode={researchMode}
          onChangeMode={(mode) => setResearchMode(mode === "research")}
          isMobile={isMobile}
          chatModel={chatModel}
          onChangeModel={(key) => { setChatModel(key); saveChatModel(key); }}
          onPatchMessage={handlePatchMessage}
          onRecordDeleted={handleRecordDeleted}
        />
        {!isMobile && (
          <motion.div
            initial={false}
            animate={{ width: historyCollapsed ? 0 : HISTORY_W }}
            transition={{ duration: 0.28, ease: [0.22, 1, 0.36, 1] }}
            style={{ overflow: "hidden", flexShrink: 0, height: "100%" }}
          >
            {historyPanel}
          </motion.div>
        )}
      </div>

      {/* Mobile history drawer */}
      {isMobile && (
        <Drawer open={historyOpen} onClose={() => setHistoryOpen(false)} width={HISTORY_W + 16}>
          {historyPanel}
        </Drawer>
      )}

      {limitModal && <LimitModal feature={limitModal} onClose={() => setLimitModal(null)} />}
    </>
  );
}
