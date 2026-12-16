"""
Quill's review of a draft: what it noticed, as notes pinned to the student's
own words.

One Haiku call through a forced tool (prompts.REVIEW_TOOL), whose schema has no
field for essay text: a note is a passage quoted from the draft, an
observation and a question. Then rules.validate_review checks all of it in
code. A quote that is not in the draft, a line that tells the student what to
write, a comment on spelling or grammar, a word about admission chances: each
costs the note it was in, and nothing is ever repaired. When that throws away
more than half the notes, or leaves nothing, the model is asked once more with
the reasons, and the better of the two answers is kept. An answer whose notes
were all thrown away is never passed off as a clean review: with nothing
better, the review has failed and the caller gives it back.

The hand-off comes before everything: rules.crisis_now on the draft before any
call, and the model's own safety flag on every reply.

As a LangGraph graph:

    START -> crisis_check -> call -> validate -> pick -> END
                  |            |       |   ^      ^
                  |            |       v   |      |
                  |            |      retry ------+   (once; unreachable model)
                  |            +------------------+   (unreachable model)
                  +-------------------------------+   (hand-off before any call)

call and retry are the same model call; retry first adds what was thrown away
and why. validate checks one reply and keeps it as a candidate unless every
note it offered was dropped; pick takes the candidate that kept more notes (a
tie goes to the retry), or answers "handoff" or "failed". State keys are
declared on ReviewState. The trace list (a debugging side channel, not state)
and the progress stream (`emit`, when the student is watching) travel in
config["configurable"], so there is no checkpointer.

The stream is the student's own page: checklist lines (`progress`) and, once a
reply has been checked, the notes that held up (screen.review), with only a
count of what was thrown out. The service has already put the draft on the
screen (screen.doc). Once a hand-off is detected nothing more of the draft or
the notes goes out, only a neutral line.

No database here, and nothing is looked up. The draft, the notes and the
model's replies are never logged: log lines carry counts and the labels of
what was dropped.
"""
import asyncio
import logging
from collections import Counter
from typing import Any, Awaitable, Callable, Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from app.llm import ModelUnavailable, tool_completion
from app.models import OWL_REVIEW_MODEL
from app.nodes.agents import screen
from app.nodes.agents.essay import prompts, rules
from app.nodes.common import clean_text

logger = logging.getLogger(__name__)

# About 2500 tokens holds eight notes; a draft over its limit also gets up to
# six cuts, each quoting a passage, so the ceiling sits a little above that. A
# ceiling costs nothing unless it is used.
REVIEW_MAX_TOKENS = 4000
ATTEMPTS = 2                    # the call, and one retry with what was wrong

HANDOFF = {"status": "handoff"}
FAILED = {"status": "failed"}

Emit = Callable[[dict], Awaitable[None]]
LABEL_CHARS = 90
REVIEW_SHOT = "review"          # the screen tab of the notes that held up (one tab, updated in place)
FINISHED = "Finished reading"   # the one line a hand-off gets: nothing of the draft or the notes


async def progress(emit: Optional[Emit], line_id: str, label: str, status: str) -> None:
    """Send one checklist line. A broken stream never stops the review, and
    nothing is logged but the error's type."""
    if emit is None:
        return
    try:
        await emit({"type": "progress", "id": line_id, "label": clean_text(label, LABEL_CHARS), "status": status})
    except Exception as exc:
        logger.warning(f"[essay_review] progress event failed: {type(exc).__name__}")


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _reasons(dropped: list[dict]) -> Counter:
    """Why notes were thrown away, as {reason: count}. A note left out only
    because there were more than twelve is not a mistake to correct."""
    return Counter(d["reason"] for d in dropped
                   if d["what"].startswith("note ") and d["reason"] != "over_the_cap")


def _thrown_out(dropped: list[dict]) -> int:
    return sum(_reasons(dropped).values())


def needs_retry(checked: Optional[dict], offered: int, dropped: list[dict]) -> bool:
    """Ask again when the reply was unusable, or when the checks threw away
    more than half the notes it offered (which covers "left nothing")."""
    if checked is None:
        return True
    return offered > 0 and _thrown_out(dropped) * 2 > offered


async def review_draft(*, kind: str, prompt_text: str, body: str, word_limit: int, school_name: str,
                       record_text: str, record: dict, others: list[dict], trace: Optional[list] = None,
                       emit: Optional[Emit] = None) -> dict:
    """Read one draft. Returns
      {"status": "ok", "review": {...}}  the review as it is saved (rules.validate_review)
      {"status": "handoff"}              the writing says the student is in danger now
      {"status": "failed"}               the model could not be reached, or nothing usable came back
                                         (an unreadable reply, or one whose every note broke a rule)
    Never raises (a cancellation, which is how the caller's deadline arrives,
    passes through).

    others: the student's other essays as [{"id", "title", "body"}], for the
    overlap check only. record_text must already be without the student's
    name. trace, when a list is passed, collects each attempt's raw reply and
    what the code dropped (for scripts/check_essay.py; the service never
    passes it). emit, when given, gets the checklist lines and the screen
    (see the module docstring); it never changes the result."""
    try:
        state: ReviewState = {
            "kind": kind, "prompt_text": prompt_text, "body": body, "word_limit": word_limit,
            "school_name": school_name, "record_text": record_text, "record": record, "others": others,
        }
        out = await REVIEW_GRAPH.ainvoke(state, config={"configurable": {"trace": trace, "emit": emit}})
        return out.get("result") or dict(FAILED)
    except Exception as exc:
        # The type only: an error raised around a prompt can carry the essay.
        logger.error(f"[essay_review] failed: {type(exc).__name__}")
        return dict(FAILED)


# ── The graph ────────────────────────────────────────────────────────────────

class ReviewState(TypedDict, total=False):
    # What the caller passed (body and prompt_text made safe by crisis_check).
    kind: str
    prompt_text: str
    body: str
    word_limit: int
    school_name: str
    record_text: str
    record: dict
    others: list
    # The run.
    prompt: str                   # the review prompt, built once
    correction: str               # what the retry added to the prompt ("" before it)
    attempt: int                  # model calls made so far
    raw: Any                      # the last reply, as the tool returned it
    unavailable: bool             # the model could not be reached: stop asking
    checked: Optional[dict]       # rules.validate_review of the last reply (None: unusable)
    dropped: list                 # what the checks threw away from the last reply, as labels
    offered: int                  # how many notes the last reply offered
    answers: list                 # each usable reply not emptied by the checks, in order
    thrown: list                  # beside answers: how many notes the checks threw out of each
    handoff: bool                 # the draft or the model says the student is in danger now
    result: dict                  # what review_draft returns


def _trace(config) -> Optional[list]:
    return (config or {}).get("configurable", {}).get("trace")


def _emit(config) -> Optional[Emit]:
    return (config or {}).get("configurable", {}).get("emit")


def _check_line(attempt: int) -> str:
    return "check" if attempt <= 1 else f"check-{attempt}"


async def crisis_check(state: ReviewState, config) -> dict:
    """The hand-off before any call. Otherwise the prompt, built once."""
    body = state.get("body")
    body = body[:rules.BODY_MAX] if isinstance(body, str) else ""
    prompt_text = state.get("prompt_text")
    prompt_text = prompt_text if isinstance(prompt_text, str) else ""
    emit = _emit(config)
    if rules.crisis_now(body):
        logger.info("[essay_review] hand-off before any call")
        await progress(emit, "read", FINISHED, "done")
        return {"body": body, "prompt_text": prompt_text, "handoff": True}
    await progress(emit, "read", f"Read your draft, {_plural(rules.word_count(body), 'word')}", "done")
    prompt = prompts.review_prompt(kind=state["kind"], prompt_text=prompt_text, body=body,
                                   word_limit=state["word_limit"], school_name=state["school_name"],
                                   record_text=state["record_text"], record=state["record"],
                                   others=state["others"])
    return {"body": body, "prompt_text": prompt_text, "prompt": prompt, "correction": "", "attempt": 0,
            "answers": [], "thrown": [], "handoff": False, "unavailable": False}


def after_crisis_check(state: ReviewState, config) -> str:
    return "pick" if state.get("handoff") else "call"


async def _ask(state: ReviewState, correction: str, config, line: str, active: str, done: str) -> dict:
    attempt = state.get("attempt", 0) + 1
    emit = _emit(config)
    await progress(emit, line, active, "active")
    # The notes tab opens, empty and active, the moment Quill starts on them
    # (one tab: a retry opens the same one again). pick closes it, done or
    # failed; a hand-off from the model's flag sends nothing more.
    await screen.review(emit, REVIEW_SHOT, [], title="Notes", status="active")
    try:
        raw = await tool_completion(model=OWL_REVIEW_MODEL, prompt=state["prompt"] + correction,
                                    tool=prompts.REVIEW_TOOL, max_tokens=REVIEW_MAX_TOKENS, label="essay_review")
    except ModelUnavailable as exc:
        logger.warning(f"[essay_review] model unavailable on attempt {attempt}: {type(exc).__name__}")
        await progress(emit, line, "Quill couldn't be reached just now", "failed")
        return {"attempt": attempt, "correction": correction, "raw": None, "unavailable": True}
    await progress(emit, line, done, "done")
    return {"attempt": attempt, "correction": correction, "raw": raw}


async def call(state: ReviewState, config) -> dict:
    return await _ask(state, "", config, "notice", "Looking at what stands out against the prompt",
                      "Noted what stands out")


async def retry(state: ReviewState, config) -> dict:
    """The one retry: the same call, told what was thrown away and why."""
    fix = prompts.correction(dict(_reasons(state.get("dropped") or [])),
                             unreadable=state.get("checked") is None)
    return await _ask(state, fix, config, "again", "Reading it once more",
                      "Read it once more")


def after_call(state: ReviewState, config) -> str:
    return "pick" if state.get("unavailable") else "validate"


async def validate(state: ReviewState, config) -> dict:
    """Check one reply in code. Nothing is repaired: a note that breaks a rule
    is dropped, with its label in `dropped`."""
    raw = state.get("raw")
    dropped: list[dict] = []
    emit = _emit(config)
    line = _check_line(state.get("attempt", 0))
    await progress(emit, line, "Checking each note against your words", "active")
    # Off the event loop: the checks read the whole draft and every other
    # essay, and the backend has one worker.
    checked = await asyncio.to_thread(
        rules.validate_review, raw, body=state["body"], prompt_text=state["prompt_text"], record=state["record"],
        others=state["others"], kind=state["kind"], word_limit=state["word_limit"],
        school_name=state["school_name"], dropped=dropped,
    )
    if checked is not None and checked.get("handoff"):
        logger.info("[essay_review] hand-off from the model's flag")
        await progress(emit, line, FINISHED, "done")
        return {"handoff": True}
    attempt = state.get("attempt", 0)
    notes = raw.get("notes") if isinstance(raw, dict) else None
    offered = len(notes) if isinstance(notes, list) else 0
    kept = len(checked["notes"]) if checked else 0
    logger.info(f"[essay_review] attempt {attempt}: {offered} notes offered, {kept} kept, "
                f"{len(checked['cuts']) if checked else 0} cuts, dropped: {dict(_reasons(dropped))}"
                + ("" if checked else " (unusable reply)"))
    trace = _trace(config)
    if trace is not None:
        trace.append({"attempt": attempt, "raw": raw, "dropped": dropped, "kept": kept,
                      "usable": checked is not None})
    # A reply whose every note was thrown away is not a clean review: it saw
    # things and could not say them within the rules, so it is never a
    # candidate, and never shown as "nothing to flag".
    answers = list(state.get("answers") or [])
    thrown = list(state.get("thrown") or [])
    out = _thrown_out(dropped)
    if checked is not None and not (offered > 0 and kept == 0):
        answers.append(checked)
        thrown.append(out)
    if checked is None:
        await progress(emit, line, "Couldn't read that answer, so none were kept", "failed")
    elif offered > 0 and kept == 0:
        await progress(emit, line, "No note pointed at your words, so none were kept", "failed")
    else:
        # Plain words: what was kept. How many were left out is on the screen's notes tab only.
        await progress(emit, line, f"Kept {_plural(kept, 'note')} that point at your words" if kept != 1
                       else "Kept 1 note that points at your words", "done")
    return {"checked": checked, "dropped": dropped, "offered": offered, "answers": answers, "thrown": thrown}


def after_validate(state: ReviewState, config) -> str:
    if state.get("handoff") or state.get("attempt", 0) >= ATTEMPTS:
        return "pick"
    if needs_retry(state.get("checked"), state.get("offered", 0), state.get("dropped") or []):
        return "retry"
    return "pick"


async def pick(state: ReviewState, config) -> dict:
    """The hand-off; else the answer that kept more notes, a tie going to the
    retry (which was told what went wrong); else a failure."""
    if state.get("handoff"):
        return {"result": dict(HANDOFF)}
    best: Optional[dict] = None
    best_thrown = 0
    thrown = state.get("thrown") or []
    for i, answer in enumerate(state.get("answers") or []):
        if best is None or len(answer["notes"]) >= len(best["notes"]):
            best = answer
            best_thrown = thrown[i] if i < len(thrown) else 0
    if best is None:
        await screen.review(_emit(config), REVIEW_SHOT, [], title="Notes", status="failed")
        return {"result": dict(FAILED)}
    await screen.review(_emit(config), REVIEW_SHOT, best.get("notes") or [], dropped=best_thrown)
    return {"result": {"status": "ok", "review": best}}


def _build_review_graph():
    g = StateGraph(ReviewState)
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


REVIEW_GRAPH = _build_review_graph()
