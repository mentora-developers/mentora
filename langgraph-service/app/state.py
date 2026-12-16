import operator
from typing import Annotated, Any, Optional
from typing_extensions import TypedDict


class ProfileSnapshot(TypedDict, total=False):
    """Mirror of the Supabase profiles table — all fields optional for partial loads."""
    id: str
    full_name: str
    email: str
    age: Optional[int]
    grade_level: Optional[int]
    education_level: Optional[str]
    location_general: Optional[str]
    onboarding_summary: Optional[str]
    onboarding_completed: bool
    strengths: list[str]
    weaknesses: list[str]
    interests: list[str]
    work_style: Optional[str]
    career_matches: list[str]
    career_certainty: Optional[str]
    mentioned_careers: list[str]
    motivations: list[str]
    biggest_concern: Optional[str]
    external_influences: list[str]
    self_confidence_level: Optional[str]
    personality_signals: list[str]
    own_words_keywords: list[str]
    conversation_tone: Optional[str]
    agent_instructions: Optional[str]
    agent_response_style: Optional[str]  # encouraging | direct | balanced | concise


class ResearchFinding(TypedDict):
    """A single top finding surfaced from a research session."""
    title: str
    url: str
    summary: str
    type: str           # competition | internship | scholarship | program | resource | article
    session_id: str
    found_at: str       # ISO timestamp


class StudentState(TypedDict, total=False):
    """
    Shared working context for the LangGraph graphs.

    Supabase is the source of truth for persistent data.
    This state holds the assembled session-scoped snapshot — it is
    refreshed from Supabase at the start of every request via load_context.

    Thread IDs:
      chat:     {user_id}_chat
      research: {user_id}_research
    """

    # ── Identity ──────────────────────────────────────────────────────────────
    user_id: str
    chat_id: Optional[str]  # the chat_sessions row this conversation is saved in, when the page sends it

    # ── Profile (loaded from Supabase on each request) ────────────────────────
    profile: ProfileSnapshot

    # ── Accumulated memory (active updates only — written to Supabase on key events)
    research_findings: list[ResearchFinding]   # top findings from research sessions
    chat_signals: list[str]                    # signals extracted from chat sessions (Haiku)

    # ── Active context (re-fetched from Supabase each request) ────────────────
    recent_research_queries: list[str]

    # ── Intermediate results (ephemeral — per-request, not persisted) ─────────
    current_response: Optional[str]
    research_results: Optional[list[dict[str, Any]]]

    # ── Chat graph internals (passed between load_context → build_prompt) ─────
    # LangGraph only carries keys declared here from one node to the next, and
    # silently drops the rest. The four record keys were once returned by
    # load_context without being declared, so build_prompt always saw an empty
    # record and the advisor's prompt said "nothing recorded" for everyone.
    _activities: list[dict[str, Any]]
    _awards: list[dict[str, Any]]
    _courses: list[dict[str, Any]]
    _scores: list[dict[str, Any]]
    _college_list: list[dict[str, Any]]
    _outreach: list[dict[str, Any]]
    _outreach_tries_left: Optional[int]
    _finder: list[dict[str, Any]]
    _finder_finds_left: Optional[int]
    # Quill's list for the advisor: titles, statuses and word counts, and the
    # names of their topic areas. Never an essay's text or its prompt.
    _essays: list[dict[str, Any]]
    _essay_topics: list[dict[str, Any]]
    _essay_reviews_left: Optional[int]
    # Poise's finished mock interviews for the advisor: mode, target, role,
    # date and the four rubric scores. Never the transcript, the notes or the
    # details the student typed.
    _interviews: list[dict[str, Any]]
    _deleted_titles: list[str]
    _recent_research: list[str]
    _chat_topics: list[str]
    _portfolio_summary: list[dict[str, Any]]
    _system_prompt: str
    # The same prompt as two blocks, so the shared one caches across students.
    _system_shared: str
    _system_student: str

    # ── Chat graph tool loop (advisor ⇄ tools, app/nodes/chat/advisor.py) ────
    # The conversation as Anthropic-format plain dicts, never SDK objects. The
    # reducer appends, so a node returns only the turns it adds: returning
    # {**state} from any chat node would send the whole history twice.
    messages: Annotated[list, operator.add]
    rounds: int        # tool rounds run in this reply (capped by MAX_TOOL_ROUNDS)
    handoffs: int      # hand-offs to another agent in this reply (app/nodes/chat/handoff.py)
    _pick: dict        # the CHAT_MODELS entry in use; the default after a decline
    _stop_reason: Optional[str]
    # After a decline, the turns before this index lose their thinking blocks.
    _strip_thinking_before: Optional[int]

    # ── Metadata ──────────────────────────────────────────────────────────────
    errors: list[str]
