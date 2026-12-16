"""
Helpers shared by the agents and the chat: cleaning what a model wrote,
rendering the student's record for a prompt, the student's "today" in their
own time zone, and the sites no search result may come from.
"""
import re
from datetime import date, datetime
from typing import Optional
from zoneinfo import ZoneInfo

from app.nodes.onboarding.intake import load_student_record, render_record_context

_EM_DASH = re.compile(r"\s*—\s*")

# Used only when a student's browser never reported a zone. The product is for
# US high schoolers, and UTC midnight would end their day at 7 or 8pm.
DEFAULT_TZ = "America/New_York"

# Social media and forums (unmoderated, and unsuitable for minors), and sites
# that sell or leak homework answers. Not exhaustive: each agent adds its own,
# and this catches the ones that must never appear.
BLOCKED_DOMAINS = [
    "reddit.com", "quora.com", "pinterest.com", "facebook.com", "instagram.com", "tiktok.com",
    "x.com", "twitter.com", "4chan.org", "tumblr.com", "discord.com", "answers.com",
    "chegg.com", "coursehero.com", "brainly.com", "studocu.com", "scribd.com", "essaypro.com",
]


def clean_text(value, limit: int) -> str:
    """Model text made safe to show: a string, no em dashes, within `limit`.

    The prompts forbid em dashes, but models still reach for them, and the
    product rule is that none reach a student. Cut on a word boundary so a
    truncated sentence does not end mid-word.
    """
    if not isinstance(value, str):
        return ""
    text = _EM_DASH.sub(", ", value).replace("—", ", ")
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    space = cut.rfind(" ")
    if space > limit * 0.6:
        cut = cut[:space]
    return cut.rstrip(" ,;:-")


def student_context(user_id: str, strict: bool = False) -> tuple[str, dict]:
    """The student's record as prompt text, plus the raw record for anything
    else the caller needs (grade, narrative gaps).

    strict is load_student_record's: a table that cannot be read raises
    instead of coming back empty, for a caller that would otherwise tell a
    student something false about a record it never saw."""
    record = load_student_record(user_id, strict=strict)
    text = render_record_context(record)
    narrative = (record.get("profile") or {}).get("narrative") or {}
    if isinstance(narrative, dict):
        if narrative.get("theme"):
            text += f"\nThrough-line in their record: {narrative['theme']}"
        if narrative.get("summary"):
            text += f"\nWho they are: {narrative['summary']}"
    return text, record


# ── Time zones ────────────────────────────────────────────────────────────────

def zone(name) -> ZoneInfo:
    try:
        return ZoneInfo(str(name)) if name else ZoneInfo(DEFAULT_TZ)
    except Exception:  # unknown name, or something that is not a zone name at all
        return ZoneInfo(DEFAULT_TZ)


def valid_zone(name) -> Optional[str]:
    """The name if it is a real IANA zone, else None."""
    if not isinstance(name, str) or not name or len(name) > 64:
        return None
    try:
        ZoneInfo(name)
        return name
    except Exception:
        return None


def local_today(tz_name, now_utc: datetime) -> date:
    """The student's calendar date at the instant now_utc."""
    return now_utc.astimezone(zone(tz_name)).date()
