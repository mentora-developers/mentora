"""
load_context — first node in the Chat graph.

Fetches the student's college application record from Supabase on every request,
so the prompt always reflects what the Portfolio page currently shows. Nothing
here is cached: the student can edit their record mid-conversation (from the
Portfolio page or through a chat tool) and the next turn must see it.

Their College List is loaded too, so the advisor can discuss it (the list
itself is only edited on its page), and their outreach board and Talon board
from the Agents page, which it can read and point to but never change.
Of their essays with Quill it gets a list only (titles, statuses, word counts
and the names of their topic areas): an essay's text, its prompt and Quill's
notes are never selected here, so they cannot reach the prompt.
Of their mock interviews with Poise it gets the finished ones only, as mode,
target, role, date and scores: the transcript, the notes and the details they
typed are never selected, so nothing they said in a mock can reach the prompt.
Research context is not loaded.
"""
import asyncio
import logging
from datetime import datetime, timezone

from app.state import StudentState
from app.db.supabase import get_supabase
from app.nodes.agents.registry import get_agent
from app.nodes.common import local_today

logger = logging.getLogger(__name__)


async def load_context(state: StudentState) -> StudentState:
    """Every read the advisor's prompt needs, fresh on each message. The
    Supabase client is blocking, so the reads run on a worker thread and these
    ~20 round trips never hold up the event loop (and with it every other
    student's request)."""
    return await asyncio.to_thread(_load, state["user_id"])


def _load(user_id: str) -> StudentState:
    supabase = get_supabase()

    def rows(table, cols, order):
        return (
            supabase.from_(table).select(cols)
            .eq("user_id", user_id).order(order).execute()
        )

    profile_res = (
        supabase.from_("profiles").select("*")
        .eq("id", user_id).maybe_single().execute()
    )

    # ids come along because the edit/delete tools address rows by id.
    activities_res = rows(
        "student_activities",
        "id, title, category, position, organization, description, grade_levels, "
        "timing, hours_per_week, weeks_per_year, continue_in_college, detail_level",
        "order_index",
    )
    awards_res  = rows("student_awards", "id, title, level, year, description", "order_index")
    courses_res = rows("student_courses", "id, name, level, grade_level, planned", "order_index")
    scores_res  = rows("student_test_scores",
                       "id, test_type, score, subject, section_scores, test_date", "test_type")

    profile = (profile_res.data if profile_res is not None else None) or {}

    # Read-only here, and never fatal: a list that fails to load just leaves
    # the section out. Capped at the 40 newest so a runaway list cannot swamp
    # the prompt, then put back in the order they were added.
    try:
        college_list = list(reversed(
            supabase.from_("college_list_items")
            .select("name, city, state, category, category_source, admission_rate, "
                    "sat_25, sat_75, act_25, act_75, net_price")
            .eq("user_id", user_id).order("created_at", desc=True).limit(40).execute().data or []
        ))
    except Exception as exc:
        logger.warning(f"[chat] college list failed to load for {user_id}: {exc}")
        college_list = []

    # Their outreach board (the Agents page's Beaker), read-only, never fatal,
    # the 40 most recently touched cards.
    try:
        outreach = (
            supabase.from_("outreach_contacts")
            .select("name, organization, stage, created_by, purpose, sent_at, last_sent_at, manual_sent_at, "
                    "follow_up_on, follow_ups_sent")
            .eq("user_id", user_id).order("updated_at", desc=True).limit(40).execute().data or []
        )
    except Exception as exc:
        logger.warning(f"[chat] outreach board failed to load for {user_id}: {exc}")
        outreach = []
    # Beaker's finds (searches) left, so the advisor never sends a student to a
    # tool that cannot start anything for them. None when it cannot be read.
    # It travels as _outreach_tries_left, which the prompt reads as searches.
    try:
        used = sum(int(r.get("used") or 0) for r in (
            supabase.from_("agent_usage").select("used").eq("user_id", user_id)
            .eq("agent", "outreach").eq("kind", "find").execute().data or []))
        tries_left = max(0, get_agent("outreach").budgets["find"][1] - used)
    except Exception as exc:
        logger.warning(f"[chat] outreach finds failed to load for {user_id}: {type(exc).__name__}")
        tries_left = None

    # Their Talon board (the Agents page's opportunity hawk): only what they
    # saved, are applying to or applied to. Read-only, never fatal, and only
    # the listing's facts: never their notes, checklist or eligibility lines.
    # Upcoming deadlines first (soonest first, counted from the student's own
    # today), then the ones with no date, then the ones that have passed
    # (marked, so the advisor never reads a closed one as the next due), cut
    # to 20. A board holds at most about 32 of these, so all are read (latest
    # deadline first, so any cut there drops the longest closed).
    try:
        talon_rows = (
            supabase.from_("finder_items")
            .select("lane, kind, status, title, provider, deadline, deadline_text, amount_text, cost_text, "
                    "verified, checked_at")
            .eq("user_id", user_id).in_("status", ["saved", "applying", "applied"])
            .order("deadline", desc=True).limit(60).execute().data or []
        )
        today = local_today(profile.get("timezone"), datetime.now(timezone.utc)).isoformat()

        def soonest(row):
            day = str(row.get("deadline") or "")[:10]
            if not day:
                return (1, "")
            return (0, day) if day >= today else (2, day)

        finder = []
        for row in sorted(talon_rows, key=soonest)[:20]:
            day = str(row.get("deadline") or "")[:10]
            finder.append({**row, "deadline_passed": bool(day) and day < today})
    except Exception as exc:
        logger.warning(f"[chat] Talon board failed to load for {user_id}: {exc}")
        finder = []
    # Talon's finds left, as for Beaker's tries. None when it cannot be read.
    try:
        found = sum(int(r.get("used") or 0) for r in (
            supabase.from_("agent_usage").select("used").eq("user_id", user_id)
            .eq("agent", "finder").eq("kind", "find").execute().data or []))
        finds_left = max(0, get_agent("finder").budgets["find"][1] - found)
    except Exception as exc:
        logger.warning(f"[chat] Talon finds failed to load for {user_id}: {exc}")
        finds_left = None

    # Their essays with Quill (the Agents page's essay owl): a list, and only a
    # list. The columns are named one by one so that body and prompt_text are
    # never read: the advisor knows what they are writing and how far along it
    # is, never what it says. The 12 most recently edited. Read-only, never
    # fatal, and a failure is logged by its type alone.
    try:
        essays = (
            supabase.from_("essays")
            .select("kind, title, school_name, prompt_key, status, word_count, word_limit, updated_at")
            .eq("user_id", user_id).order("updated_at", desc=True).limit(12).execute().data or []
        )
    except Exception as exc:
        logger.warning(f"[chat] essays failed to load for {user_id}: {type(exc).__name__}")
        essays = []
    # The areas on their ideas board, by name and status: never the notes,
    # which hold their brainstorm answers. The 20 most recently touched.
    try:
        essay_topics = (
            supabase.from_("essay_topics").select("area, status")
            .eq("user_id", user_id).order("updated_at", desc=True).limit(20).execute().data or []
        )
    except Exception as exc:
        logger.warning(f"[chat] essay topics failed to load for {user_id}: {type(exc).__name__}")
        essay_topics = []
    # Quill's reviews left, as for Beaker's tries. None when it cannot be read.
    try:
        read = sum(int(r.get("used") or 0) for r in (
            supabase.from_("agent_usage").select("used").eq("user_id", user_id)
            .eq("agent", "essay").eq("kind", "review").execute().data or []))
        reviews_left = max(0, get_agent("essay").budgets["review"][1] - read)
    except Exception as exc:
        logger.warning(f"[chat] Quill reviews failed to load for {user_id}: {type(exc).__name__}")
        reviews_left = None

    # Their finished mock interviews with Poise (the Agents page's interview
    # heron): what it was for and the four rubric scores, nothing else. The
    # columns are named one by one so that the transcript, the feedback notes
    # and the details they typed are never read: the advisor knows how a
    # practice went, never what they said in it. The 10 newest. Read-only,
    # never fatal, and a failure is logged by its type alone.
    try:
        interviews = (
            supabase.from_("interview_mocks")
            .select("mode, target, role, created_at, scores")
            .eq("user_id", user_id).eq("status", "done")
            .order("created_at", desc=True).limit(10).execute().data or []
        )
    except Exception as exc:
        logger.warning(f"[chat] interview mocks failed to load for {user_id}: {type(exc).__name__}")
        interviews = []

    # Only the keys it sets: messages has an appending reducer.
    return {
        "profile":     profile,
        "_activities": activities_res.data or [],
        "_awards":     awards_res.data or [],
        "_courses":    courses_res.data or [],
        "_scores":     scores_res.data or [],
        "_college_list": college_list,
        "_outreach": outreach,
        "_outreach_tries_left": tries_left,
        "_finder": finder,
        "_finder_finds_left": finds_left,
        "_essays": essays,
        "_essay_topics": essay_topics,
        "_essay_reviews_left": reviews_left,
        "_interviews": interviews,
    }
