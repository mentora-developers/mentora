import { useState } from "react";
import { motion } from "framer-motion";
import FeedbackModal from "./FeedbackModal.jsx";
import { useTheme } from "../../lib/ThemeContext.jsx";
import { isEnabled } from "../../lib/features.js";
import { PixelBeakIcon } from "../ui/PixelIcons.jsx";
import { TEXT_MUTED } from "../ui/tokens.js";

const FONT = "'Outfit', 'Raleway', sans-serif";

// Labels sit at the text floor (0.9rem). Five of them fit from 360px up; on a
// narrower phone only the active tab shows its word; the others are hidden
// visually only, so screen readers still read every tab's name.
const NAV_CSS = `
@media (max-width: 359px) { .mn-label[data-active="false"] { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; } }
`;

const NAV_ITEMS = [
  {
    key: "colleges",
    label: "Colleges",
    path: "/college-list",
    icon: (active) => (
      <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={active ? 2.5 : 2} strokeLinecap="round" strokeLinejoin="round">
        <path d="M21.42 10.92a1 1 0 0 0-.02-1.84L12.83 5.18a2 2 0 0 0-1.66 0L2.6 9.08a1 1 0 0 0 0 1.83l8.57 3.91a2 2 0 0 0 1.66 0z"/><path d="M22 10v6"/><path d="M6 12.5V16a6 3 0 0 0 12 0v-3.5"/>
      </svg>
    ),
  },
  {
    key: "chat",
    label: "Chat",
    path: "/chat",
    icon: (active) => (
      <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={active ? 2.5 : 2} strokeLinecap="round" strokeLinejoin="round">
        <path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z" />
      </svg>
    ),
  },
  {
    key: "portfolio",
    label: "Portfolio",
    path: "/portfolio",
    icon: (active) => (
      <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={active ? 2.5 : 2} strokeLinecap="round" strokeLinejoin="round">
        <rect x="2" y="7" width="20" height="14" rx="2" ry="2"/><path d="M16 21V5a2 2 0 0 0-2-2h-4a2 2 0 0 0-2 2v16"/>
      </svg>
    ),
  },
  {
    key: "agents",
    label: "Agents",
    path: "/agents",
    icon: () => <PixelBeakIcon size={22} />,
  },
  {
    key: "profile",
    label: "Profile",
    path: "/profile",
    icon: (active) => (
      <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={active ? 2.5 : 2} strokeLinecap="round" strokeLinejoin="round">
        <path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/>
        <circle cx="12" cy="7" r="4"/>
      </svg>
    ),
  },
];

export default function MobileNav({ activePath, navigate }) {
  const [feedbackOpen, setFeedbackOpen] = useState(false);
  const { accent, accentRgb } = useTheme();

  return (
    <>
    <button
      onClick={() => setFeedbackOpen(true)}
      style={{
        position: "fixed",
        left: 12, bottom: "calc(60px + env(safe-area-inset-bottom, 0px) + 12px)",
        width: 44, height: 44, borderRadius: "50%",
        background: accent, border: "none", cursor: "pointer",
        display: "flex", alignItems: "center", justifyContent: "center",
        boxShadow: `0 4px 16px rgba(${accentRgb},0.35)`,
        zIndex: 101,
      }}
      aria-label="Feedback"
    >
      <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="#fff" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
        <path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/>
      </svg>
    </button>
    {feedbackOpen && <FeedbackModal onClose={() => setFeedbackOpen(false)} />}
    <style>{NAV_CSS}</style>
    <nav style={{
      position: "fixed",
      bottom: 0, left: 0, right: 0,
      height: 60,
      background: "rgba(255,255,255,0.96)",
      backdropFilter: "blur(12px)",
      WebkitBackdropFilter: "blur(12px)",
      borderTop: `1px solid rgba(${accentRgb},0.08)`,
      display: "flex", alignItems: "stretch",
      zIndex: 100,
      boxShadow: "0 -2px 16px rgba(15,23,42,0.06)",
      paddingBottom: "env(safe-area-inset-bottom, 0px)",
    }}>
      {NAV_ITEMS.filter((i) => isEnabled(i.key)).map((item) => {
        const isActive = activePath === item.path || activePath?.startsWith(item.path + "/");
        return (
          <motion.button
            key={item.key}
            onClick={() => navigate(item.path)}
            aria-current={isActive ? "page" : undefined}
            whileTap={{ scale: 0.9 }}
            transition={{ duration: 0.1 }}
            style={{
              flex: 1,
              display: "flex", flexDirection: "column",
              alignItems: "center", justifyContent: "center",
              gap: 2,
              border: "none", background: "transparent",
              cursor: "pointer",
              color: isActive ? accent : TEXT_MUTED,
              padding: "4px 0",
              minWidth: 44, minHeight: 44,
            }}
          >
            {item.icon(isActive)}
            <span className="mn-label" data-active={isActive ? "true" : "false"} style={{
              fontFamily: FONT,
              fontSize: "0.9rem",
              fontWeight: isActive ? 700 : 500,
              letterSpacing: "-0.01em",
              lineHeight: 1.1,
              whiteSpace: "nowrap",
            }}>
              {item.label}
            </span>
          </motion.button>
        );
      })}
    </nav>
    </>
  );
}
