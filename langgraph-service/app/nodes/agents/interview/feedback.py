"""
Poise's feedback on a mock interview: notes on each answer, pinned to the
student's own words, and a 1 to 5 score on each part of the rubric.

One call to POISE_FEEDBACK_MODEL (Sonnet 5.5) with structured output
(prompts.FEEDBACK_SCHEMA), whose schema has no field for a sample answer. Then
rules.validate_feedback checks all of it in code: a quote that is not the
student's, a line that hands them words to say, talks about admission or an
offer, or comments on grammar costs the note it was in, and nothing is ever
repaired. When the reply is unusable, or a reply that should have been scored
lost its rubric, the model is asked once more with the reasons, and the better
of the two answers is kept.

Why not llm.tool_completion or llm.json_completion: Sonnet 5.5 refuses a
forced tool choice (a 400), which tool_completion always sends, and
json_completion asks OpenAI first and then reads the first block of an
Anthropic reply, which on a model that thinks by default is a thinking block.
So this call goes through the app's one Anthropic client (llm._anthropic) with
output_config's json_schema format, which constrains the reply to the schema
and does work on this model.

The hand-off comes before everything: rules.crisis_now on every student line
before any call, and the model's own safety flag on every reply.

As a LangGraph graph, the same shape as Quill's review (essay/review.py):

    START -> crisis_check -> call -> validate -> pick -> END
                  |            |       |   ^      ^
                  |            |       v   |      |
                  |            |      retry ------+   (once; unreachable model)
                  |            +------------------+   (unreachable model)
                  +-------------------------------+   (hand-off before any call)

call and retry are the same structured call; retry first adds what was thrown
away and why. validate checks one reply and keeps it as a candidate when
anything is left of it (rules.validate_feedback returns None when every note
and habit was dropped); pick keeps the better candidate (_better), or answers
the hand-off or None. State keys are declared on FeedbackState. The trace
list (a debugging side channel, not state) and the progress stream (`emit`,
for the student's checklist and Poise's screen) travel in
config["configurable"], as Talon's do, so there is no checkpointer.

What the stream carries: checklist lines (writing notes, checking each note
against the student's words, one more read, scoring), the notes that held up
(screen.review, with how many were thrown out) and the rubric
(screen.scores). The hand-off sends nothing at all from here: no note, no
score, no line saying why. A broken stream never stops the run.

No database here, and nothing is looked up. The transcript, the notes and the
model's replies are never logged: log lines carry counts, the labels of what
was dropped, and an exception's type.
"""
import asyncio
import json
import logging
from collections import Counter
from typing import Any, Optional, TypedDict

import anthropic
from langgraph.graph import END, START, StateGraph

import app.llm as llm
from app import costs
from app.models import POISE_FEEDBACK_MODEL
from app.nodes.agents import screen
from app.nodes.agents.interview import prompts, rules
from app.nodes.common import clean_text

logger = logging.getLogger(__name__)

# A ceiling, not a spend: thinking and the reply share it. Ten questions with
# two notes each, three habits and four reasons come to about 2500 tokens of
# reply; the rest is room to think. A ceiling costs nothing unless used.
FEEDBACK_MAX_TOKENS = 16000
# Sonnet 5.5 thinks by default. Medium is the middle of its range: enough to
# judge an answer against a rubric, without paying for long deliberation.
# scripts/check_interview.py prints what each call cost.
FEEDBACK_EFFORT = "medium"
# A refusal by the model's safety classifiers is retried on the next model
# down inside the same call (the server-side fallback beta), so a student who
# talked about something hard still gets notes. If the API turns the beta
# down (a 400), the same call is sent once without it, and the log says so;
# scripts/check_interview.py shows it too. False switches it off.
USE_FALLBACK = True
FALLBACK_BETA = "server-side-fallback-2026-07-01"
ATTEMPTS = 2                    # the call, and one retry with what was wrong

SAFETY = {"safety": True, "feedback": None, "scores": None}

LABEL_CHARS = 90
# The rubric's words, as the report shows them (src/lib/interview.js RUBRIC).
RUBRIC_LABELS = {"examples": "Specific examples", "structure": "Clear structure", "why": "Knows why",
                 "conversation": "Conversation"}


async def progress_line(emit, line_id: str, label: str, status: str) -> None:
    """Send one checklist line. Never raises: a broken stream never stops the
    work. (Talon's lives in outreach/research.py, which imports the search
    modules; nothing of Poise's does.)"""
    if emit is None:
        return
    try:
        await emit({"type": "progress", "id": line_id, "label": clean_text(label, LABEL_CHARS), "status": status})
    except Exception as exc:
        logger.warning(f"[interview_feedback] progress event failed: {type(exc).__name__}")


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def review_notes(feedback: Optional[dict]) -> list[dict]:
    """The checked notes as the screen shows them: each pinned to the
    student's own quote, with the question it answered."""
    out = []
    if not isinstance(feedback, dict):
        return out
    for q in feedback.get("questions") or []:
        if not isinstance(q, dict):
            continue
        for half in (q.get("worked"), q.get("try")):
            if isinstance(half, dict) and half.get("quote") and half.get("text"):
                out.append({"quote": half["quote"], "observation": half["text"], "question": q.get("question") or ""})
    for h in feedback.get("habits") or []:
        if isinstance(h, dict) and h.get("quote") and h.get("text"):
            out.append({"quote": h["quote"], "observation": h["text"], "question": ""})
    return out


def score_rows(scores: Optional[dict]) -> list[dict]:
    """The rubric as the screen shows it, in the report's order."""
    rows = []
    for key in rules.RUBRIC:
        entry = (scores or {}).get(key)
        if isinstance(entry, dict) and entry.get("score") is not None:
            rows.append({"label": RUBRIC_LABELS.get(key, key), "score": entry.get("score"),
                         "note": entry.get("reason") or ""})
    return rows


def _reasons(dropped: list[dict]) -> Counter:
    """Why things were thrown away, as {reason: count}. Something left out
    only because there were too many is not a mistake to correct."""
    return Counter(d.get("reason") for d in dropped if isinstance(d, dict) and d.get("reason") != "over_the_cap")


def _crisis(transcript) -> bool:
    return any(rules.crisis_now(text) for _, text in rules.student_lines(transcript))


async def _call(system: str, prompt: str) -> Optional[dict]:
    """One structured call. The parsed reply, or None when it could not be
    read (a refusal, a cut-off reply, no text block). Raises when the API
    cannot be reached; the caller turns that into a failed run."""
    if USE_FALLBACK:
        try:
            return await _send(system, prompt, fallback=True)
        except anthropic.BadRequestError:
            logger.warning("[interview_feedback] the fallback beta was refused (400); sending without it")
    return await _send(system, prompt, fallback=False)


async def _send(system: str, prompt: str, *, fallback: bool) -> Optional[dict]:
    kwargs = {
        "model": POISE_FEEDBACK_MODEL,
        "max_tokens": FEEDBACK_MAX_TOKENS,
        "system": system,
        "messages": [{"role": "user", "content": prompt}],
    }
    body: dict = {"output_config": {"effort": FEEDBACK_EFFORT,
                                    "format": {"type": "json_schema", "schema": prompts.FEEDBACK_SCHEMA}}}
    if fallback:
        body["fallbacks"] = "default"
        kwargs["extra_headers"] = {"anthropic-beta": FALLBACK_BETA}
    # In extra_body so an older SDK that does not know the parameters still
    # sends them.
    kwargs["extra_body"] = body
    message = await llm._anthropic.messages.create(**kwargs)

    stop = getattr(message, "stop_reason", None)
    usage = getattr(message, "usage", None)
    costs.record_anthropic("interview_feedback", POISE_FEEDBACK_MODEL, usage)
    logger.info(f"[interview_feedback] stop={stop} in={getattr(usage, 'input_tokens', '?')} "
                f"out={getattr(usage, 'output_tokens', '?')}")
    if stop in ("refusal", "max_tokens"):
        return None
    # The last text block: after a fallback, any text before the switch is
    # the declining model's and may be cut off.
    for block in reversed(list(getattr(message, "content", None) or [])):
        if getattr(block, "type", None) == "text":
            try:
                parsed = json.loads(getattr(block, "text", "") or "")
            except (TypeError, ValueError):
                return None
            return parsed if isinstance(parsed, dict) else None
    return None


def _better(a: Optional[tuple], b: Optional[tuple]) -> Optional[tuple]:
    """Of two checked results, the one with a rubric, then the one with more
    notes. A tie goes to `b` (the retry, which was told what went wrong)."""
    if a is None:
        return b
    if b is None:
        return a

    def rank(result):
        feedback, scores = result
        return (scores is not None, len(feedback["questions"]) + len(feedback["habits"]))
    return b if rank(b) >= rank(a) else a


async def write_feedback(mode, target, role, details, transcript, *, thin: bool,
                         trace: Optional[list] = None, emit=None) -> Optional[dict]:
    """Notes and scores for one mock. Returns
      {"safety": False, "feedback": dict, "scores": dict | None}   checked, in the stored shapes
      {"safety": True, "feedback": None, "scores": None}           the student is in danger now
      None                                                         unreachable, or nothing usable came back
    Never raises (a cancellation, which is how the caller's deadline arrives,
    passes through).

    thin: the student said under rules.SCORE_WORDS words; no rubric is asked
    for or kept. trace, when a list is passed, collects each attempt's raw
    reply and what the code dropped (for scripts/check_interview.py; the
    service never passes it). emit, when given, gets the checklist lines and
    the screen events (see the module docstring)."""
    try:
        state: FeedbackState = {"mode": mode, "target": target, "role": role, "details": details,
                                "transcript": transcript, "thin": bool(thin)}
        out = await FEEDBACK_GRAPH.ainvoke(state, config={"configurable": {"trace": trace, "poise": {"emit": emit}}})
        return out.get("result")
    except Exception as exc:
        # The type only: an error raised around a prompt can carry the transcript.
        logger.error(f"[interview_feedback] failed: {type(exc).__name__}")
        return None


# ── The graph ────────────────────────────────────────────────────────────────

class FeedbackState(TypedDict, total=False):
    # What the caller passed.
    mode: Any
    target: Any
    role: Any
    details: Any
    transcript: Any
    thin: bool
    # The run.
    prompt: str                   # the user prompt, built once (the system prompt is prompts.FEEDBACK_SYSTEM)
    correction: str               # what the retry added to the prompt ("" before it)
    attempt: int                  # model calls made so far
    raw: Any                      # the last parsed reply (None: unreadable)
    unavailable: bool             # the call raised: stop asking
    checked: Optional[tuple]      # rules.validate_feedback of the last reply: (feedback, scores) or None
    dropped: list                 # what the checks threw away from the last reply, as labels
    answers: list                 # each usable (feedback, scores), in order
    handoff: bool                 # the transcript or the model says the student is in danger now
    result: Optional[dict]        # what write_feedback returns


def _trace(config) -> Optional[list]:
    return (config or {}).get("configurable", {}).get("trace")


def _emit(config):
    return ((config or {}).get("configurable", {}).get("poise") or {}).get("emit")


async def crisis_check(state: FeedbackState, config) -> dict:
    """The hand-off before any call. Otherwise the prompt, built once."""
    if _crisis(state.get("transcript")):
        logger.info("[interview_feedback] hand-off before any call")
        return {"handoff": True}
    prompt = prompts.feedback_user(state.get("mode"), state.get("target"), state.get("role"), state.get("details"),
                                   state.get("transcript"), thin=state.get("thin", False))
    return {"prompt": prompt, "correction": "", "attempt": 0, "answers": [], "handoff": False,
            "unavailable": False}


def after_crisis_check(state: FeedbackState, config) -> str:
    return "pick" if state.get("handoff") else "call"


async def _ask(state: FeedbackState, correction: str) -> dict:
    attempt = state.get("attempt", 0) + 1
    try:
        raw = await _call(prompts.FEEDBACK_SYSTEM, state["prompt"] + correction)
    except Exception as exc:
        logger.warning(f"[interview_feedback] call failed on attempt {attempt}: {type(exc).__name__}")
        return {"attempt": attempt, "correction": correction, "raw": None, "unavailable": True}
    return {"attempt": attempt, "correction": correction, "raw": raw}


def _review_shot(attempt: int) -> str:
    """The notes tab of one attempt: "review", then "review-2", so a retry
    never overwrites what the student already watched."""
    return "review" if attempt <= 1 else f"review-{attempt}"


async def _open_notes(emit, attempt: int) -> None:
    """The notes tab opens, empty and active, the moment the model starts on
    them, so the screen is never a still page while the strip says work is
    under way. Closed by validate (done or failed) or, when the call cannot be
    made, here (failed). A hand-off from the model's flag sends nothing more."""
    await screen.review(emit, _review_shot(attempt), [], title="Notes", status="active")


async def _notes_failed(emit, attempt: int) -> None:
    await screen.review(emit, _review_shot(attempt), [], title="Notes", status="failed")


async def call(state: FeedbackState, config) -> dict:
    emit = _emit(config)
    await progress_line(emit, "notes", "Writing notes on your answers", "active")
    await _open_notes(emit, state.get("attempt", 0) + 1)
    out = await _ask(state, "")
    if out.get("unavailable"):
        await _notes_failed(emit, out["attempt"])
        await progress_line(emit, "notes", "Couldn't write notes just now", "failed")
    else:
        await progress_line(emit, "notes", "Wrote notes on your answers", "done")
    return out


async def retry(state: FeedbackState, config) -> dict:
    """The one retry: the same call, told what was thrown away and why."""
    emit = _emit(config)
    await progress_line(emit, "notes-2", "Reading it once more", "active")
    await _open_notes(emit, state.get("attempt", 0) + 1)
    fix = prompts.correction(dict(_reasons(state.get("dropped") or [])),
                             unreadable=state.get("checked") is None)
    out = await _ask(state, fix)
    if out.get("unavailable"):
        await _notes_failed(emit, out["attempt"])
        await progress_line(emit, "notes-2", "Couldn't read it again just now", "failed")
    else:
        await progress_line(emit, "notes-2", "Read it once more", "done")
    return out


def after_call(state: FeedbackState, config) -> str:
    return "pick" if state.get("unavailable") else "validate"


async def validate(state: FeedbackState, config) -> dict:
    """The model's safety flag first, then the checks in code. Nothing is
    repaired: what breaks a rule is dropped, with its label in `dropped`."""
    raw = state.get("raw")
    if isinstance(raw, dict) and raw.get("safety") is True:
        logger.info("[interview_feedback] hand-off from the model's flag")
        return {"handoff": True}
    attempt = state.get("attempt", 0)
    emit = _emit(config)
    line = "check" if attempt <= 1 else f"check-{attempt}"
    await progress_line(emit, line, "Checking each note against your words", "active")
    dropped: list[dict] = []
    checked = await asyncio.to_thread(rules.validate_feedback, raw, state.get("transcript"),
                                      thin=state.get("thin", False), dropped=dropped)
    offered_q = len(raw.get("questions") or []) if isinstance(raw, dict) and isinstance(
        raw.get("questions"), list) else 0
    logger.info(
        f"[interview_feedback] attempt {attempt}: {offered_q} questions offered, "
        f"{len(checked[0]['questions']) if checked else 0} kept, "
        f"{len(checked[0]['habits']) if checked else 0} habits, "
        f"scores {'kept' if checked and checked[1] else 'none'}, dropped: {dict(_reasons(dropped))}"
        + ("" if checked else " (unusable reply)"))
    trace = _trace(config)
    if trace is not None:
        trace.append({"attempt": attempt, "raw": raw, "dropped": dropped, "usable": checked is not None})
    answers = list(state.get("answers") or [])
    thrown = sum(_reasons(dropped).values())
    if checked is not None:
        answers.append(checked)
        notes = review_notes(checked[0])
        await screen.review(emit, _review_shot(attempt), notes, title="Notes that held up", dropped=thrown)
        kept = len(checked[0]["questions"]) + len(checked[0]["habits"])
        # Plain words: what was kept. How many were left out is on the screen's notes tab only.
        label = (f"Kept {_plural(kept, 'note')} that point at your words" if kept != 1
                 else "Kept 1 note that points at your words")
        await progress_line(emit, line, label, "done")
    else:
        await _notes_failed(emit, attempt)
        await progress_line(emit, line, "No note pointed at your words, so none were kept", "failed")
    return {"checked": checked, "dropped": dropped, "answers": answers}


def after_validate(state: FeedbackState, config) -> str:
    """Ask again when the reply was unusable, or when one that should have
    been scored lost its rubric."""
    if state.get("handoff") or state.get("attempt", 0) >= ATTEMPTS:
        return "pick"
    checked = state.get("checked")
    lost_rubric = checked is not None and not state.get("thin", False) and checked[1] is None
    return "retry" if checked is None or lost_rubric else "pick"


async def pick(state: FeedbackState, config) -> dict:
    """The hand-off; else the better answer (_better); else None."""
    if state.get("handoff"):
        return {"result": dict(SAFETY)}
    best: Optional[tuple] = None
    for answer in state.get("answers") or []:
        best = _better(best, answer)
    if best is None:
        return {"result": None}
    feedback, scores = best
    emit = _emit(config)
    if scores is not None:
        await progress_line(emit, "scores", "Scoring your answers", "active")
        await screen.scores(emit, "scores", [], title="Practice scores", status="active")
        await screen.scores(emit, "scores", score_rows(scores), title="Practice scores")
        await progress_line(emit, "scores", "Scored your answers", "done")
    elif state.get("thin", False):
        await progress_line(emit, "scores", "Too few words to score this time", "done")
    else:
        await progress_line(emit, "scores", "Couldn't keep the scores this time", "failed")
    return {"result": {"safety": False, "feedback": feedback, "scores": scores}}


def _build_feedback_graph():
    g = StateGraph(FeedbackState)
    g.add_node("crisis_check", crisis_check)
    g.add_node("call", call)
    g.add_node("validate", validate)
    g.add_node("retry", retry)
    g.add_node("pick", pick)
    g.add_edge(START, "crisis_check")
    g.add_conditional_edges("crisis_check", after_crisis_check, ["call", "pick"])
    g.add_conditional_edges("call", after_call, ["validate", "pick"])
    g.add_conditional_edges("retry", after_call, ["validate", "pick"])
    g.add_conditional_edges("validate", after_validate, ["retry", "pick"])
    g.add_edge("pick", END)
    return g.compile()


FEEDBACK_GRAPH = _build_feedback_graph()
