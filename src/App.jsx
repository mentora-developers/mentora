import { Suspense, lazy, useEffect, useState } from "react";
import { Routes, Route, Navigate, useNavigate, useParams, useLocation } from "react-router-dom";
import { supabase } from "./lib/supabase.js";
import { ThemeProvider } from "./lib/ThemeContext.jsx";
import { warmBackend } from "./lib/backend.js";
import LandingPage from "./pages/LandingPage.jsx";
import AuthPage from "./pages/AuthPage.jsx";
import OnboardingPage from "./pages/OnboardingPage.jsx";
import ChatPage from "./pages/ChatPage.jsx";
import ProfilePage from "./pages/ProfilePage.jsx";
import CollegeListPage from "./pages/CollegeListPage.jsx";
import PortfolioPage from "./pages/PortfolioPage.jsx";
import AgentsHubPage from "./pages/AgentsHubPage.jsx";
import OutreachBoardPage from "./pages/OutreachBoardPage.jsx";
import OutreachNewPage from "./pages/OutreachNewPage.jsx";
import OutreachReviewPage from "./pages/OutreachReviewPage.jsx";
import FinderBoardPage from "./pages/FinderBoardPage.jsx";
import FinderNewPage from "./pages/FinderNewPage.jsx";
import EssayHomePage from "./pages/EssayHomePage.jsx";
import EssayEditorPage from "./pages/EssayEditorPage.jsx";
import InterviewHomePage from "./pages/InterviewHomePage.jsx";
import InterviewCallPage from "./pages/InterviewCallPage.jsx";
import InterviewReportPage from "./pages/InterviewReportPage.jsx";
import CounselorPage from "./pages/CounselorPage.jsx";
import CounselorSchedulePage from "./pages/CounselorSchedulePage.jsx";
import CounselorStudentPage from "./pages/CounselorStudentPage.jsx";
import CounselorRecordPage from "./pages/CounselorRecordPage.jsx";
import PrivacyPolicyPage from "./pages/PrivacyPolicyPage.jsx";
import TermsOfServicePage from "./pages/TermsOfServicePage.jsx";
import Sidebar from "./components/common/Sidebar.jsx";
import MobileNav from "./components/common/MobileNav.jsx";
import ErrorBoundary from "./components/common/ErrorBoundary.jsx";
import { useIsMobile } from "./hooks/useIsMobile.js";
import { HOME_PATH } from "./lib/features.js";
import { getValidUser } from "./lib/auth.js";
import { rememberJoinCode } from "./lib/counselor.js";
import { dropAllDrafts } from "./components/agents/essay/editor/useAutosave.js";

// Dev only: the agent screens fed a recorded run, to look at without signing in.
const AgentScreenPreview = import.meta.env.DEV ? lazy(() => import("./pages/dev/AgentScreenPreview.jsx")) : null;

// Routes that show the persistent sidebar
const SIDEBAR_ROUTES = ["/chat", "/profile", "/college-list", "/portfolio", "/agents"];

// The counselor side (/counselor and everything under it) is unlisted and has
// its own shell: it is never in SIDEBAR_ROUTES, and nothing in the student app
// links to it.
const onCounselorSide = (path) => path === "/counselor" || path.startsWith("/counselor/");

// Captured at module load, before the Supabase client strips the URL hash.
// After clicking the email-confirmation link the user lands here with auth
// tokens in the hash — that's our signal to forward them into the app.
const INITIAL_HASH = typeof window !== "undefined" ? window.location.hash : "";
const CAME_FROM_AUTH = /access_token|type=signup|type=recovery/.test(INITIAL_HASH);

if (typeof window !== "undefined") warmBackend();

// Decide where a freshly-authenticated user should land:
// onboarded → HOME_PATH (the Agents hub); not yet → continue onboarding.
// A counselor is left where they are: one who has just confirmed their email
// lands on /counselor, and must stay there instead of being sent into the
// student onboarding.
//
// That confirmation link only returns to /counselor when the address is on
// Supabase's list of allowed redirects. When it is not, the link opens the
// home page instead, so an account made on the counselor page carries a note
// saying so (`counselor_signup`, set by CounselorPage's sign-up) and is sent
// back there. The note is the account's own metadata, which its owner can
// edit: it only picks the page a new account lands on, never what it may see.
// Signing in on /auth is left alone: that page sends people on by itself.
async function routeAfterAuth(user, navigate) {
  if (onCounselorSide(window.location.pathname)) return;
  const onAuthPage = window.location.pathname === "/auth";
  const { data: profile } = await supabase
    .from("profiles")
    .select("onboarding_completed")
    .eq("id", user.id)
    .single();
  // Checked again: they may have opened the counselor side while that loaded.
  if (onCounselorSide(window.location.pathname)) return;
  if (profile?.onboarding_completed) { navigate(HOME_PATH, { replace: true }); return; }
  const madeOnCounselorPage = !onAuthPage && user.user_metadata?.counselor_signup === true;
  navigate(madeOnCounselorPage ? "/counselor" : "/onboarding", { replace: true });
}

function AppShell({ children }) {
  const location = useLocation();
  const navigate = useNavigate();
  const isMobile = useIsMobile();

  // Post-auth routing — handles the email-confirmation redirect (which lands on
  // "/") and any sign-in that happens while the app is open. Only acts from the
  // entry points so it never hijacks a logged-in user browsing the landing page.
  useEffect(() => {
    // Validated against the server, not just read from localStorage. Trusting
    // getSession() here meant a dead token still routed the student into the app,
    // where the page's own getUser() guard bounced them straight back to /auth,
    // and round and round.
    getValidUser().then((user) => {
      if (!user) return;
      // Unsaved essay words Quill's editor kept in this tab belong to whoever
      // typed them. Once a student is known to be signed in here, anyone
      // else's are removed (their own stay, to be given back to them).
      dropAllDrafts({ keep: user.id });
      const path = window.location.pathname;
      if (CAME_FROM_AUTH || path === "/auth") routeAfterAuth(user, navigate);
    });

    const { data: { subscription } } = supabase.auth.onAuthStateChange((event, session) => {
      if (event !== "SIGNED_IN" || !session?.user) return;
      dropAllDrafts({ keep: session.user.id });
      const path = window.location.pathname;
      if (path === "/" || path === "/auth") routeAfterAuth(session.user, navigate);
    });
    return () => subscription.unsubscribe();
  }, [navigate]);

  const showSidebar = SIDEBAR_ROUTES.some(
    (p) => location.pathname === p || location.pathname.startsWith(p + "/")
  );

  return (
    <>
      {showSidebar && !isMobile && (
        <Sidebar activePath={location.pathname} navigate={navigate} />
      )}
      {children}
      {showSidebar && isMobile && (
        <MobileNav activePath={location.pathname} navigate={navigate} />
      )}
    </>
  );
}

// ─── Route wrappers ───────────────────────────────────────────────────────────

function ChatRoute() {
  const navigate = useNavigate();
  return <ChatPage navigate={navigate} />;
}

function ProfileRoute() {
  const navigate = useNavigate();
  return <ProfilePage navigate={navigate} />;
}

function PrivacyPolicyRoute() {
  const navigate = useNavigate();
  return <PrivacyPolicyPage navigate={navigate} />;
}

function TermsOfServiceRoute() {
  const navigate = useNavigate();
  return <TermsOfServicePage navigate={navigate} />;
}

function CollegeListRoute() {
  const navigate = useNavigate();
  return <CollegeListPage navigate={navigate} />;
}

function PortfolioRoute() {
  const navigate = useNavigate();
  return <PortfolioPage navigate={navigate} />;
}

function AgentsHubRoute() {
  const navigate = useNavigate();
  return <AgentsHubPage navigate={navigate} />;
}

function OutreachBoardRoute() {
  const navigate = useNavigate();
  return <OutreachBoardPage navigate={navigate} />;
}

// The flow's prefill fields. Only these key the page: the Gmail return
// parameters (?gmail=, &code=) are stripped by the page itself, and remounting
// on that would drop the notice and the flow it restores.
function prefillKey(search) {
  let q;
  try { q = new URLSearchParams(search); } catch { return ""; }
  return ["goal", "name", "org", "url", "try"].map((k) => q.get(k) || "").join("|");
}

function OutreachNewRoute() {
  const navigate = useNavigate();
  const location = useLocation();
  // Opening the flow from another prefilled link (a goal, a person) starts it
  // fresh instead of keeping the last one's state.
  return <OutreachNewPage key={prefillKey(location.search)} navigate={navigate} />;
}

function OutreachReviewRoute() {
  const navigate = useNavigate();
  const { contactId } = useParams();
  return <OutreachReviewPage navigate={navigate} contactId={contactId} />;
}

function FinderBoardRoute() {
  const navigate = useNavigate();
  return <FinderBoardPage navigate={navigate} />;
}

function FinderNewRoute() {
  const navigate = useNavigate();
  const location = useLocation();
  // Opened from another lane link (the board's empty state, its lane filter):
  // start fresh on that lane instead of keeping the last one's state.
  let lane = "";
  try { lane = new URLSearchParams(location.search).get("lane") || ""; } catch { lane = ""; }
  return <FinderNewPage key={lane} navigate={navigate} search={location.search} />;
}

function EssayHomeRoute() {
  const navigate = useNavigate();
  return <EssayHomePage navigate={navigate} />;
}

function EssayEditorRoute() {
  const navigate = useNavigate();
  const { essayId } = useParams();
  // Keyed on the essay: opening another one starts the editor fresh, so one
  // essay's text, unsaved words and open review never carry into the next.
  return <EssayEditorPage key={essayId} navigate={navigate} essayId={essayId} />;
}

function InterviewHomeRoute() {
  const navigate = useNavigate();
  return <InterviewHomePage navigate={navigate} />;
}

function InterviewCallRoute() {
  const navigate = useNavigate();
  const { mockId } = useParams();
  // Keyed on the mock: one call's session, clock and captions never carry
  // into another's, and the credential held for this mock is taken once.
  return <InterviewCallPage key={mockId} navigate={navigate} mockId={mockId} />;
}

function InterviewReportRoute() {
  const navigate = useNavigate();
  const { mockId } = useParams();
  return <InterviewReportPage key={mockId} navigate={navigate} mockId={mockId} />;
}

// ─── The counselor side (unlisted) ───────────────────────────────────────────

function CounselorRoute() {
  const navigate = useNavigate();
  return <CounselorPage navigate={navigate} />;
}

function CounselorScheduleRoute() {
  const navigate = useNavigate();
  return <CounselorSchedulePage navigate={navigate} />;
}

// Both student pages are keyed on the student: opening another one starts the
// page fresh, so one student's shared record is never left on screen under
// the next student's name while theirs loads.
function CounselorStudentRoute() {
  const navigate = useNavigate();
  const { studentId } = useParams();
  return <CounselorStudentPage key={studentId} navigate={navigate} studentId={studentId} />;
}

function CounselorRecordRoute() {
  const navigate = useNavigate();
  const { studentId } = useParams();
  return <CounselorRecordPage key={studentId} navigate={navigate} studentId={studentId} />;
}

// /join?code=XXXX: the link a counselor hands to students. It keeps the code
// and opens Profile, where the "My school" card shows it filled in and says
// what joining shares. Nothing is joined until the student presses Join there.
// A signed-out student is sent to sign in by Profile as usual, and finds the
// code waiting the next time they open it.
function JoinRoute() {
  const navigate = useNavigate();
  const location = useLocation();
  useEffect(() => {
    let code = "";
    try { code = new URLSearchParams(location.search).get("code") || ""; } catch { code = ""; }
    rememberJoinCode(code);
    navigate("/profile", { replace: true });
  }, [location.search, navigate]);
  return <div style={{ minHeight: "100vh", background: "#F5F5F5" }} />;
}

// True if a Supabase session is stored — checked synchronously so we never flash
// the landing page to a logged-in user who's about to be redirected.
function hasStoredSession() {
  try {
    return Object.keys(localStorage).some((k) => k.startsWith("sb-") && k.endsWith("-auth-token"));
  } catch {
    return false;
  }
}

// Root "/" route: logged-out users see the landing page immediately; logged-in
// users see a neutral screen while AppShell redirects them (no landing flash).
// Falls back to the landing page if no redirect happens (e.g. stale token).
function RootRoute() {
  const [showLanding, setShowLanding] = useState(() => !hasStoredSession());
  useEffect(() => {
    if (showLanding) return;
    const t = setTimeout(() => setShowLanding(true), 1200);
    return () => clearTimeout(t);
  }, [showLanding]);
  if (!showLanding) return <div style={{ minHeight: "100vh", background: "#F5F5F5" }} />;
  return <LandingPage />;
}

// ─── App ──────────────────────────────────────────────────────────────────────

export default function App() {
  return (
    <ThemeProvider>
    <AppShell>
      <Routes>
        <Route path="/auth" element={<AuthPage />} />
        <Route path="/onboarding" element={<ErrorBoundary><OnboardingPage /></ErrorBoundary>} />
        <Route path="/chat" element={<ErrorBoundary><ChatRoute /></ErrorBoundary>} />
        <Route path="/profile" element={<ProfileRoute />} />
        {/* A retired page (2026-12-16): old links and bookmarks land on the Agents hub. */}
        {/* Retired features: old links and bookmarks land on the Agents hub. */}
        {["/quest", "/roadmap", "/roadmap/*", "/scorecard"].map((path) => (
          <Route key={path} path={path} element={<Navigate to="/agents" replace />} />
        ))}
        <Route path="/college-list" element={<ErrorBoundary><CollegeListRoute /></ErrorBoundary>} />
        <Route path="/portfolio" element={<ErrorBoundary><PortfolioRoute /></ErrorBoundary>} />
        <Route path="/agents" element={<ErrorBoundary><AgentsHubRoute /></ErrorBoundary>} />
        <Route path="/agents/outreach" element={<ErrorBoundary><OutreachBoardRoute /></ErrorBoundary>} />
        <Route path="/agents/outreach/new" element={<ErrorBoundary><OutreachNewRoute /></ErrorBoundary>} />
        <Route path="/agents/outreach/:contactId" element={<ErrorBoundary><OutreachReviewRoute /></ErrorBoundary>} />
        <Route path="/agents/finder" element={<ErrorBoundary><FinderBoardRoute /></ErrorBoundary>} />
        <Route path="/agents/finder/new" element={<ErrorBoundary><FinderNewRoute /></ErrorBoundary>} />
        <Route path="/agents/essay" element={<ErrorBoundary><EssayHomeRoute /></ErrorBoundary>} />
        <Route path="/agents/essay/:essayId" element={<ErrorBoundary><EssayEditorRoute /></ErrorBoundary>} />
        <Route path="/agents/interview" element={<ErrorBoundary><InterviewHomeRoute /></ErrorBoundary>} />
        <Route path="/agents/interview/:mockId/call" element={<ErrorBoundary><InterviewCallRoute /></ErrorBoundary>} />
        <Route path="/agents/interview/:mockId" element={<ErrorBoundary><InterviewReportRoute /></ErrorBoundary>} />
        <Route path="/join" element={<JoinRoute />} />
        <Route path="/counselor" element={<ErrorBoundary><CounselorRoute /></ErrorBoundary>} />
        <Route path="/counselor/schedule" element={<ErrorBoundary><CounselorScheduleRoute /></ErrorBoundary>} />
        <Route path="/counselor/students/:studentId" element={<ErrorBoundary><CounselorStudentRoute /></ErrorBoundary>} />
        <Route path="/counselor/students/:studentId/record" element={<ErrorBoundary><CounselorRecordRoute /></ErrorBoundary>} />
        <Route path="/privacy" element={<PrivacyPolicyRoute />} />
        <Route path="/terms" element={<TermsOfServiceRoute />} />
        {AgentScreenPreview && (
          <Route path="/dev/agent-screen" element={<Suspense fallback={null}><AgentScreenPreview /></Suspense>} />
        )}
        <Route path="/" element={<RootRoute />} />
        <Route path="*" element={<LandingPage />} />
      </Routes>
    </AppShell>
    </ThemeProvider>
  );
}
