"""
The agent's screen: what an agent actually looked at, streamed so the student
can watch it work, the way a person watches someone else's browser.

Every event is a record of something that happened, never a dramatisation:
  search    a query that ran and the results it really returned
  page      a page that was opened, with its real title, address and the start
            of the text that was read (or that it would not open)
  notes     the facts that survived the checks, each with the page it came from
  compose   a draft email, once it is written (it lands on the review page too)
  doc       the student's own text being read (Quill's draft, Poise's transcript
            as plain text), exactly as they wrote or said it
  review    notes pinned to a quoted passage of the student's own words, and how
            many notes the checks threw out
  transcript  the interview, line by line, interviewer and student
  scores    a rubric: each row a label and a whole score from 1 to 5

Shape (one SSE event, beside the checklist's "progress" ones):
  {"type": "screen", "id": "search-1", "kind": "search", "status": "active" | "done" | "failed", ...}
The same id updates one tab in place, as a checklist line does.

Only public web text and the student's own words go out here, to the student's
own page. Nothing is logged. A broken stream never stops the work.
"""
from __future__ import annotations

import logging
import re
from typing import Awaitable, Callable, Optional
from urllib.parse import urlsplit

from app.nodes.common import clean_text

logger = logging.getLogger(__name__)

Emit = Callable[[dict], Awaitable[None]]

RESULTS_SHOWN = 6
TITLE_CHARS = 120
SNIPPET_CHARS = 220
EXCERPT_CHARS = 900
QUERY_CHARS = 160
NOTE_CHARS = 240
BODY_CHARS = 4000
STATUSES = ("active", "done", "failed")
DOC_CHARS = 20000
QUOTE_CHARS = 300
OBSERVATION_CHARS = 400
QUESTION_CHARS = 240
REVIEW_NOTES = 12
LINE_CHARS = 1200
TRANSCRIPT_LINES = 200
SPEAKERS = ("interviewer", "student")
SCORE_LABEL_CHARS = 60
SCORE_NOTE_CHARS = 240
SCORE_ROWS = 10


def domain(url) -> str:
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def _safe_url(url) -> str:
    """Only http(s) addresses reach the page, so a link there can never run script."""
    if not isinstance(url, str):
        return ""
    url = url.strip()[:2000]
    return url if urlsplit(url).scheme in ("http", "https") else ""


def _own_words(value, limit: int, *, keep_lines: bool = False) -> str:
    """The student's own words, kept as written: no em dash swap (a quote must
    still match the draft), only control characters out and the length capped."""
    if not isinstance(value, str):
        return ""
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", value.replace("\r\n", "\n").replace("\r", "\n"))
    if keep_lines:
        text = re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+\n", "\n", text))
    else:
        text = re.sub(r"\s+", " ", text)
    return text.strip()[:limit]


def _score(value) -> Optional[int]:
    if isinstance(value, bool):
        return None
    try:
        n = round(float(value))
    except (TypeError, ValueError, OverflowError):
        return None
    return min(5, max(1, n))


def results(found) -> list[dict]:
    out = []
    for r in found or []:
        if not isinstance(r, dict):
            continue
        url = _safe_url(r.get("url"))
        if not url:
            continue
        out.append({"title": clean_text(r.get("title") or "", TITLE_CHARS) or domain(url), "url": url,
                    "domain": domain(url), "snippet": clean_text(r.get("snippet") or r.get("content") or "", SNIPPET_CHARS)})
        if len(out) >= RESULTS_SHOWN:
            break
    return out


async def show(emit: Optional[Emit], shot_id: str, kind: str, status: str = "done", **fields) -> None:
    """Send one screen event. Never raises."""
    if emit is None:
        return
    event = {"type": "screen", "id": str(shot_id), "kind": kind,
             "status": status if status in STATUSES else "done", **fields}
    try:
        await emit(event)
    except Exception as exc:
        logger.warning(f"[screen] event failed: {type(exc).__name__}")


async def search(emit, shot_id: str, query: str, found=None, *, status: str = "active") -> None:
    await show(emit, shot_id, "search", status, query=clean_text(query or "", QUERY_CHARS),
               results=results(found) if found is not None else [])


async def page(emit, shot_id: str, url: str, *, title: str = "", text: str = "", status: str = "active") -> None:
    url = _safe_url(url)
    if not url:
        return
    await show(emit, shot_id, "page", status, url=url, domain=domain(url),
               title=clean_text(title or "", TITLE_CHARS), excerpt=clean_text(text or "", EXCERPT_CHARS))


async def notes(emit, shot_id: str, facts, *, title: str = "What checked out") -> None:
    kept = []
    for f in facts or []:
        if not isinstance(f, dict):
            continue
        text = clean_text(f.get("text") or "", NOTE_CHARS)
        url = _safe_url(f.get("url"))
        if text:
            kept.append({"text": text, "url": url, "domain": domain(url)})
    if kept:
        await show(emit, shot_id, "notes", "done", title=clean_text(title, 60), notes=kept[:8])


async def compose(emit, shot_id: str, *, to: str = "", subject: str = "", body: str = "", status: str = "done") -> None:
    await show(emit, shot_id, "compose", status, to=clean_text(to or "", 160), subject=clean_text(subject or "", 200),
               body=(body or "")[:BODY_CHARS])


async def doc(emit, shot_id: str, *, title: str, text: str, status: str = "done") -> None:
    """The student's own text, as the agent reads it (a draft, or a transcript as plain text)."""
    await show(emit, shot_id, "doc", status, source="text", title=clean_text(title or "", TITLE_CHARS),
               text=_own_words(text, DOC_CHARS, keep_lines=True))


async def review(emit, shot_id: str, notes, *, title: str = "", dropped: int = 0, status: str = "done") -> None:
    """Notes pinned to a quoted passage of the student's words, and how many the checks threw out.
    The screen heads them with the agent's name ("Quill's notes", "Poise's notes"), so the
    default title is empty: only an agent-neutral title would be worth sending."""
    kept = []
    for n in notes or []:
        if not isinstance(n, dict):
            continue
        quote = _own_words(n.get("quote"), QUOTE_CHARS)
        observation = clean_text(n.get("observation") or "", OBSERVATION_CHARS)
        if not quote or not observation:
            continue
        kept.append({"quote": quote, "observation": observation,
                     "question": clean_text(n.get("question") or "", QUESTION_CHARS)})
        if len(kept) >= REVIEW_NOTES:
            break
    try:
        dropped = min(99, max(0, int(dropped or 0)))
    except (TypeError, ValueError, OverflowError):
        dropped = 0
    await show(emit, shot_id, "review", status, title=clean_text(title or "", 60), notes=kept, dropped=dropped)


async def transcript(emit, shot_id: str, lines, *, title: str = "Your interview", status: str = "done") -> None:
    """The interview, line by line. Only the two speakers there were."""
    kept = []
    for line in lines or []:
        if not isinstance(line, dict) or line.get("speaker") not in SPEAKERS:
            continue
        text = _own_words(line.get("text"), LINE_CHARS)
        if text:
            kept.append({"speaker": line["speaker"], "text": text})
        if len(kept) >= TRANSCRIPT_LINES:
            break
    await show(emit, shot_id, "transcript", status, title=clean_text(title or "", 60), lines=kept)


async def scores(emit, shot_id: str, rows, *, title: str = "Practice scores", status: str = "done") -> None:
    """A rubric: each row a label and a whole score from 1 to 5, with an optional note."""
    kept = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        label = clean_text(r.get("label") or "", SCORE_LABEL_CHARS)
        score = _score(r.get("score"))
        if not label or score is None:
            continue
        kept.append({"label": label, "score": score, "note": clean_text(r.get("note") or "", SCORE_NOTE_CHARS)})
        if len(kept) >= SCORE_ROWS:
            break
    await show(emit, shot_id, "scores", status, title=clean_text(title or "", 60), rows=kept)
