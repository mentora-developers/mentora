import { createContext, useContext, useEffect, useRef, useState } from "react";
import { motion, AnimatePresence } from "framer-motion";
import { modelLabel } from "../../lib/chatModels.js";
import { ResultCard, SourcesSection } from "../common/ResearchResults.jsx";
import ChatHandoffCard from "../agents/ChatHandoffCard.jsx";
import ChatDeleteCard from "./ChatDeleteCard.jsx";
import { useAgentInk } from "../ui/tokens.js";

// The pieces a chat conversation is drawn with: the advisor's avatar, the
// markdown it writes in, the typing dots, a research result and a message.
// Kept apart from ChatPage so any other surface can draw a conversation the
// same way; ChatPage imports them from here unchanged.

export const NAVY    = "#141413";
export const SG      = "'Outfit', 'Raleway', sans-serif";
export const JK      = "'Outfit', 'Raleway', sans-serif";

// The smallest font size, in px, anything in a message may use. 0 (the
// default) keeps every size as ChatPage has always drawn it; a smaller surface
// can raise it (ChatMinTextSize) so no line there is under 0.9rem.
const MinTextContext = createContext(0);
export const ChatMinTextSize = MinTextContext.Provider;
function useFontSize() {
  const min = useContext(MinTextContext);
  return (px) => Math.max(px, min);
}

const IconCopy  = ({ size = 13, color = "currentColor" }) => (
  <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke={color} strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <rect x="9" y="9" width="13" height="13" rx="2"/>
    <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>
  </svg>
);
export const IconSearch = ({ size = 13, color = "currentColor" }) => (
  <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke={color} strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
    <circle cx="11" cy="11" r="8"/><path d="m21 21-4.35-4.35"/>
  </svg>
);

// ─── Streaming visualization ──────────────────────────────────────────────────

export const STREAMING_CSS = `
@keyframes streamPulse {
  0%, 100% { box-shadow: 0 1px 4px rgba(0,0,0,0.04), 0 0 0 1.5px rgba(var(--accent-rgb),0.15); }
  50%       { box-shadow: 0 2px 16px rgba(var(--accent-rgb),0.1),  0 0 0 1.5px rgba(var(--accent-rgb),0.4); }
}
@keyframes streamSweep {
  0%   { transform: translateX(-100%); opacity: 0.6; }
  60%  { transform: translateX(0%);    opacity: 1; }
  100% { transform: translateX(100%);  opacity: 0; }
}
.streaming-bubble {
  animation: streamPulse 2s ease-in-out infinite;
  position: relative; overflow: hidden;
}
.streaming-bubble::before {
  content: "";
  position: absolute; top: 0; left: 0; right: 0; height: 2px;
  background: linear-gradient(90deg, transparent, var(--accent-light), var(--accent), transparent);
  animation: streamSweep 1.8s ease-in-out infinite;
  border-radius: 2px 2px 0 0;
}
`;

export function TypingIndicator() {
  return (
    <div style={{ display: "flex", alignItems: "center", gap: 5, padding: "2px 0" }}>
      {[0, 1, 2].map((i) => (
        <motion.div
          key={i}
          animate={{ y: [0, -4, 0], opacity: [0.3, 0.8, 0.3] }}
          transition={{ duration: 0.8, repeat: Infinity, delay: i * 0.16, ease: "easeInOut" }}
          style={{ width: 6, height: 6, borderRadius: "50%", background: "#6a6760", flexShrink: 0 }}
        />
      ))}
    </div>
  );
}

// ─── Agent avatar ─────────────────────────────────────────────────────────────

export function AgentAvatar({ size = 28 }) {
  return (
    <img src="/favicon.png" alt="" aria-hidden="true" width={size} height={size}
      style={{ display: "block", width: size, height: size, borderRadius: "50%", flexShrink: 0 }} />
  );
}

// ─── Markdown renderer ────────────────────────────────────────────────────────

export function Inline({ text, color = NAVY }) {
  const fs = useFontSize();
  const tokens = [];
  const re = /(\*\*([^*]+)\*\*|\*([^*]+)\*|`([^`]+)`)/g;
  let last = 0, m;
  while ((m = re.exec(text)) !== null) {
    if (m.index > last) tokens.push({ t: "text", v: text.slice(last, m.index) });
    if (m[0].startsWith("**"))    tokens.push({ t: "bold",   v: m[2] });
    else if (m[0].startsWith("`")) tokens.push({ t: "code",  v: m[4] });
    else                           tokens.push({ t: "italic", v: m[3] });
    last = m.index + m[0].length;
  }
  if (last < text.length) tokens.push({ t: "text", v: text.slice(last) });
  return (
    <>
      {tokens.map((tok, i) => {
        if (tok.t === "bold")   return <strong key={i} style={{ fontWeight: 700, color }}>{tok.v}</strong>;
        if (tok.t === "italic") return <em key={i} style={{ fontStyle: "italic" }}>{tok.v}</em>;
        if (tok.t === "code")   return <code key={i} style={{ fontFamily: "monospace", fontSize: fs(12.5), background: "#f5f0e8", border: "1px solid #e2e8f0", borderRadius: 4, padding: "1px 5px", color: "#334155" }}>{tok.v}</code>;
        return <span key={i}>{tok.v}</span>;
      })}
    </>
  );
}

// GFM-style pipe tables, e.g. "| # | Program | Key Detail |" over a
// "|---|---|---|" separator row.
export function isTableRow(line) {
  return /\|/.test(line) && line.trim() !== "";
}
export function isTableSeparator(line) {
  return /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/.test(line);
}
export function splitTableRow(line) {
  const trimmed = line.trim().replace(/^\|/, "").replace(/\|$/, "");
  return trimmed.split("|").map((c) => c.trim());
}

export function MarkdownRenderer({ text, streaming = false }) {
  const fs = useFontSize();
  const lines = text.split("\n");
  const blocks = [];
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (/^### /.test(line)) { blocks.push({ type: "h3", text: line.slice(4) }); i++; continue; }
    if (/^## /.test(line))  { blocks.push({ type: "h2", text: line.slice(3) }); i++; continue; }
    if (/^# /.test(line))   { blocks.push({ type: "h1", text: line.slice(2) }); i++; continue; }
    if (/^---+$/.test(line.trim())) { blocks.push({ type: "hr" }); i++; continue; }
    if (/^[-*+] /.test(line)) {
      const items = [];
      while (i < lines.length && /^[-*+] /.test(lines[i])) { items.push(lines[i].replace(/^[-*+] /, "")); i++; }
      blocks.push({ type: "ul", items }); continue;
    }
    if (/^\d+\. /.test(line)) {
      const items = [];
      while (i < lines.length && /^\d+\. /.test(lines[i])) { items.push(lines[i].replace(/^\d+\. /, "")); i++; }
      blocks.push({ type: "ol", items }); continue;
    }
    if (isTableRow(line) && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
      const header = splitTableRow(line);
      i += 2;
      const rows = [];
      while (i < lines.length && isTableRow(lines[i])) { rows.push(splitTableRow(lines[i])); i++; }
      blocks.push({ type: "table", header, rows }); continue;
    }
    if (line.trim() === "") { blocks.push({ type: "spacer" }); i++; continue; }
    blocks.push({ type: "p", text: line }); i++;
  }

  const lastBlockIdx = blocks.length - 1;
  const cursor = streaming ? (
    <motion.span animate={{ opacity: [1, 0, 1] }} transition={{ duration: 0.7, repeat: Infinity }}
      style={{ display: "inline-block", width: 2, height: "0.9em", background: "var(--accent)", marginLeft: 2, borderRadius: 1, verticalAlign: "text-bottom" }} />
  ) : null;

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 0 }}>
      {blocks.map((block, bi) => {
        const isLast = bi === lastBlockIdx;
        const cur = isLast ? cursor : null;

        if (block.type === "spacer") return <div key={bi} style={{ height: 6 }} />;
        if (block.type === "hr")     return <hr key={bi} style={{ border: "none", borderTop: "1px solid #e2e8f0", margin: "8px 0" }} />;
        if (block.type === "h1")     return <p key={bi} style={{ fontFamily: JK, fontWeight: 700, fontSize: fs(17), color: NAVY, lineHeight: 1.35, margin: "10px 0 4px" }}><Inline text={block.text}/>{cur}</p>;
        if (block.type === "h2")     return <p key={bi} style={{ fontFamily: JK, fontWeight: 700, fontSize: fs(15), color: NAVY, lineHeight: 1.4,  margin: "8px 0 3px"  }}><Inline text={block.text}/>{cur}</p>;
        if (block.type === "h3")     return <p key={bi} style={{ fontFamily: SG, fontWeight: 700, fontSize: fs(12.5), color: "#3d3d3a", lineHeight: 1.4, margin: "6px 0 2px", textTransform: "uppercase", letterSpacing: "0.05em" }}><Inline text={block.text} color="#3d3d3a"/>{cur}</p>;
        if (block.type === "ul")     return (
          <ul key={bi} style={{ paddingLeft: 18, margin: "4px 0", display: "flex", flexDirection: "column", gap: 3 }}>
            {block.items.map((item, ii) => (
              <li key={ii} style={{ fontFamily: SG, fontSize: fs(14), color: NAVY, lineHeight: 1.65, listStyleType: "disc" }}>
                <Inline text={item}/>{isLast && ii === block.items.length - 1 ? cursor : null}
              </li>
            ))}
          </ul>
        );
        if (block.type === "ol") return (
          <ol key={bi} style={{ paddingLeft: 18, margin: "4px 0", display: "flex", flexDirection: "column", gap: 3 }}>
            {block.items.map((item, ii) => (
              <li key={ii} style={{ fontFamily: SG, fontSize: fs(14), color: NAVY, lineHeight: 1.65 }}>
                <Inline text={item}/>{isLast && ii === block.items.length - 1 ? cursor : null}
              </li>
            ))}
          </ol>
        );
        if (block.type === "table") return (
          <div key={bi} style={{ overflowX: "auto", margin: "8px 0" }}>
            <table style={{ borderCollapse: "collapse", width: "100%", fontFamily: SG, fontSize: fs(13.5) }}>
              <thead>
                <tr>
                  {block.header.map((cell, ci) => (
                    <th key={ci} style={{ textAlign: "left", padding: "7px 12px", borderBottom: "1.5px solid #e2e8f0", color: NAVY, fontWeight: 700, whiteSpace: "nowrap" }}>
                      <Inline text={cell}/>
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {block.rows.map((row, ri) => (
                  <tr key={ri}>
                    {row.map((cell, ci) => (
                      <td key={ci} style={{ textAlign: "left", padding: "7px 12px", borderBottom: "1px solid #eef0f2", color: NAVY, lineHeight: 1.55, verticalAlign: "top" }}>
                        <Inline text={cell}/>
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        );
        return <p key={bi} style={{ fontFamily: SG, fontSize: fs(14), color: NAVY, lineHeight: 1.7, margin: 0 }}><Inline text={block.text}/>{cur}</p>;
      })}
    </div>
  );
}

// ─── Typewriter hook ──────────────────────────────────────────────────────────

export function useTypewriter(targetText, active) {
  const [displayed, setDisplayed] = useState(() => active ? "" : targetText);
  const posRef = useRef(active ? 0 : targetText.length);
  const rafRef = useRef(null);

  useEffect(() => {
    if (!active) {
      if (rafRef.current) { cancelAnimationFrame(rafRef.current); rafRef.current = null; }
      posRef.current = targetText.length;
      setDisplayed(targetText);
      return;
    }
    if (rafRef.current) cancelAnimationFrame(rafRef.current);
    const tick = () => {
      const pos = posRef.current;
      const len = targetText.length;
      if (pos < len) {
        const behind = len - pos;
        const step = behind > 40 ? 5 : behind > 15 ? 2 : 1;
        const next = Math.min(pos + step, len);
        posRef.current = next;
        setDisplayed(targetText.slice(0, next));
      }
      rafRef.current = requestAnimationFrame(tick);
    };
    rafRef.current = requestAnimationFrame(tick);
    return () => { if (rafRef.current) { cancelAnimationFrame(rafRef.current); rafRef.current = null; } };
  }, [targetText, active]);

  return displayed;
}

// ─── Message ──────────────────────────────────────────────────────────────────

const RESEARCHING_STEPS = ["Searching the web…", "Reading sources…", "Putting it together…"];

export function ResearchingIndicator() {
  const fs = useFontSize();
  const [step, setStep] = useState(0);
  useEffect(() => {
    const iv = setInterval(() => setStep((s) => (s + 1) % RESEARCHING_STEPS.length), 2200);
    return () => clearInterval(iv);
  }, []);
  return (
    <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
      <span style={{ width: 14, height: 14, border: "2px solid rgba(var(--accent-rgb),0.25)", borderTopColor: "var(--accent)", borderRadius: "50%", animation: "spinner-rotate 0.8s linear infinite", flexShrink: 0 }} />
      <AnimatePresence mode="wait">
        <motion.span key={step} initial={{ opacity: 0, y: 4 }} animate={{ opacity: 1, y: 0 }} exit={{ opacity: 0, y: -4 }} transition={{ duration: 0.2 }}
          style={{ fontFamily: SG, fontSize: fs(13.5), color: "#1d1b18" }}>
          {RESEARCHING_STEPS[step]}
        </motion.span>
      </AnimatePresence>
    </div>
  );
}

export function ResearchMessage({ msg, isMobile = false }) {
  const fs = useFontSize();
  return (
    <motion.div
      initial={{ opacity: 0, y: 6 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ duration: 0.22, ease: [0.22, 1, 0.36, 1] }}
      style={{ display: "flex", gap: 11, marginBottom: 20, paddingRight: isMobile ? 24 : 40, alignItems: "flex-start" }}
    >
      <AgentAvatar size={30} />
      <div style={{ flex: 1, minWidth: 0, maxWidth: 640 }}>
        <div style={{
          background: "rgba(var(--accent-rgb),0.05)",
          border: "1.5px solid rgba(var(--accent-rgb),0.22)",
          borderRadius: "3px 16px 16px 16px",
          padding: "16px 18px",
        }}>
          <div style={{ display: "flex", alignItems: "center", gap: 6, marginBottom: msg.researching ? 0 : 14 }}>
            <IconSearch size={13} color="color-mix(in srgb, var(--accent) 100%, black 42%)" />
            <span style={{ fontFamily: SG, fontSize: fs(11), fontWeight: 700, letterSpacing: "0.06em", color: "color-mix(in srgb, var(--accent) 100%, black 42%)" }}>
              Research
            </span>
          </div>
          {msg.researching ? (
            <ResearchingIndicator />
          ) : (
            <>
              <div style={{ display: "flex", flexDirection: "column", gap: 10 }}>
                {(msg.results || []).map((r, i) => <ResultCard key={r.url || i} result={r} index={i} />)}
              </div>
              <SourcesSection sources={msg.sources} />
            </>
          )}
        </div>
      </div>
    </motion.div>
  );
}

// The student's bubble is the accent as a button fill: darkened only as far
// as its white text needs to read (4.5:1). The time under it is that same
// solid white, since no paler tone reads on every accent.
//
// The cards under a reply (an agent offer or run, and the deletes the advisor
// asked about) save their state onto this message through onPatch(msgId,
// patch). The page binds onPatch to the conversation this message was drawn
// in, so a run that ends after the student moves on lands where it belongs.
// onDeleted(offer) lets the page confirm a delete the way it confirms any
// other change to the record.
export function Message({ msg, isMobile = false, onPatch, onDeleted }) {
  const fs = useFontSize();
  const ink = useAgentInk();
  const [copied, setCopied] = useState(false);
  const isUser      = msg.role === "user";
  const isStreaming  = Boolean(msg.streaming);
  const displayedText = useTypewriter(msg.content || "", isStreaming);
  // The message as last drawn: a card may answer after an await, when the
  // handler it holds was made from an older render.
  const msgRef = useRef(msg);
  msgRef.current = msg;
  const deleteOffers = Array.isArray(msg.deleteOffers) ? msg.deleteOffers : [];

  const handleRunChange = (run) => {
    onPatch?.(msgRef.current.id, { agentRun: run });
  };
  const handleDeleteChange = (nextOffer) => {
    const current = Array.isArray(msgRef.current.deleteOffers) ? msgRef.current.deleteOffers : [];
    const next = current.map((o) => (o.kind === nextOffer.kind && o.id === nextOffer.id ? nextOffer : o));
    onPatch?.(msgRef.current.id, { deleteOffers: next });
    if (nextOffer.state === "deleted") onDeleted?.(nextOffer);
  };

  const handleCopy = () => {
    navigator.clipboard?.writeText(msg.content).catch(() => {});
    setCopied(true);
    setTimeout(() => setCopied(false), 1800);
  };

  if (isUser) {
    return (
      <motion.div
        initial={{ opacity: 0, y: 6 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ duration: 0.2, ease: [0.22, 1, 0.36, 1] }}
        style={{ display: "flex", justifyContent: "flex-end", marginBottom: 20, paddingLeft: isMobile ? 32 : 80 }}
      >
        <div style={{
          background: ink.button.bg,
          borderRadius: "16px 16px 3px 16px",
          padding: "13px 18px",
          maxWidth: 520,
          boxShadow: "0 2px 10px rgba(var(--accent-rgb),0.2)",
        }}>
          <p style={{ fontFamily: SG, fontSize: fs(15.5), color: ink.button.fg, lineHeight: 1.65, margin: 0 }}>{msg.content}</p>
          <p style={{ fontFamily: SG, fontSize: fs(10), color: ink.button.fg, marginTop: 5, textAlign: "right" }}>{msg.time}</p>
        </div>
      </motion.div>
    );
  }

  if (msg.type === "research") {
    return <ResearchMessage msg={msg} isMobile={isMobile} />;
  }

  return (
    <motion.div
      initial={{ opacity: 0, y: 6 }}
      animate={{ opacity: 1, y: 0 }}
      transition={{ duration: 0.22, ease: [0.22, 1, 0.36, 1] }}
      style={{ display: "flex", gap: 11, marginBottom: 20, paddingRight: isMobile ? 24 : 80, alignItems: "flex-start" }}
    >
      <AgentAvatar size={30} />
      <div style={{ flex: 1, minWidth: 0 }}>
        <div
          className={isStreaming ? "streaming-bubble" : undefined}
          style={{
            background: "#fff",
            borderRadius: "3px 16px 16px 16px",
            padding: "16px 18px",
            border: isStreaming
              ? "1px solid rgba(var(--accent-rgb),0.25)"
              : "1px solid rgba(var(--accent-rgb),0.1)",
            boxShadow: isStreaming
              ? "0 0 0 1px rgba(var(--accent-rgb),0.08), 0 4px 20px rgba(var(--accent-rgb),0.1)"
              : "0 2px 12px rgba(var(--accent-rgb),0.06), 0 1px 4px rgba(15,23,42,0.04)",
            maxWidth: 600,
          }}
        >
          {displayedText
            ? <MarkdownRenderer text={displayedText} streaming={isStreaming} />
            : !msg.agentRun && deleteOffers.length === 0 && <TypingIndicator />
          }
          {msg.agentRun && (
            <ChatHandoffCard run={msg.agentRun} isMobile={isMobile} streaming={isStreaming} onRunChange={handleRunChange} />
          )}
          {deleteOffers.map((offer) => (
            <ChatDeleteCard key={`${offer.kind}:${offer.id}`} offer={offer} streaming={isStreaming} isMobile={isMobile}
              onChange={handleDeleteChange} />
          ))}
          {!isStreaming && msg.content && (
            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", marginTop: 10, paddingTop: 8, borderTop: "1px solid #f1f5f9" }}>
              <p style={{ fontFamily: SG, fontSize: fs(10), color: "#6a6760" }}>
                {msg.time}
                {modelLabel(msg.model) && <span style={{ marginLeft: 8, fontWeight: 600 }}>{modelLabel(msg.model)}</span>}
              </p>
              <button
                onClick={handleCopy}
                style={{ display: "flex", alignItems: "center", gap: 4, padding: "3px 8px", borderRadius: 5, border: "1px solid #f1f5f9", background: copied ? "#f0fdf4" : "transparent", color: copied ? "#10b981" : "#6a6760", fontFamily: SG, fontSize: fs(11), fontWeight: 600, cursor: "pointer", transition: "all 0.15s" }}
              >
                <IconCopy size={11} color={copied ? "#10b981" : "#6a6760"} />
                {copied ? "Copied" : "Copy"}
              </button>
            </div>
          )}
        </div>
      </div>
    </motion.div>
  );
}
