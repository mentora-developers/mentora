"""
Poise's screen: what finish_mock and retry_feedback send on the stream, and
the two routes as SSE.

- The feedback graph's lines and screen events, in order (one call; a retry;
  the hand-off sends nothing).
- The service's: fetching, reading (with the transcript), the graph's, done;
  a second finish and a pending one send nothing but the answer; the hand-off
  sends one neutral line and not a word of the transcript; a retry reads
  again without fetching.
- The routes: the stream's order, the final event exactly the old JSON
  answer, refusals still plain HTTP, and no error message in the logs.

Reuses test_interview_service.py's world (the scripted voice line, the
in-memory database). The real feedback graph runs where it matters, behind a
fake Anthropic client.

    python3 -m pytest tests/test_interview_stream.py
"""
import asyncio
import json
import logging
from types import SimpleNamespace as NS

import pytest

from tests.test_interview_service import (  # noqa: F401  (p and client are fixtures)
    CRISIS, GOOD, U, call, client, final, p, run, started, streamed,
)

# The fixtures pytest finds here by name; listed so they count as used.
__all__ = ["client", "p"]

import app.llm as llm  # noqa: E402
from app.nodes.agents.interview import feedback, rules  # noqa: E402
from app.nodes.agents.interview import service as svc  # noqa: E402
from tests.test_interview_rules import TRANSCRIPT, _raw  # noqa: E402


def _client(replies: list):
    async def create(**kw):
        reply = replies.pop(0) if len(replies) > 1 else replies[0]
        if isinstance(reply, Exception):
            raise reply
        return NS(stop_reason="end_turn", usage=NS(input_tokens=1, output_tokens=1),
                  content=[NS(type="text", text=json.dumps(reply))])
    return NS(messages=NS(create=create))


def recorder():
    events: list = []

    async def emit(event):
        events.append(event)
    return events, emit


def shape(events) -> list[str]:
    """Each event as "id:status" (a line) or "screen:kind:id" (a tab done),
    "screen:kind:id:active" / ":failed" otherwise."""
    out = []
    for e in events:
        if e["type"] == "progress":
            out.append(f"{e['id']}:{e['status']}")
        else:
            tail = "" if e["status"] == "done" else f":{e['status']}"
            out.append(f"screen:{e['kind']}:{e['id']}{tail}")
    return out


def opened_empty(events, shot_id) -> dict:
    """The active event that opened a tab: no content yet."""
    e = next(e for e in events if e["type"] == "screen" and e["id"] == shot_id and e["status"] == "active")
    assert e.get("notes", e.get("rows")) == []
    return e


# ── The feedback graph ────────────────────────────────────────────────────────

def test_one_call_sends_notes_check_review_and_scores_in_order(monkeypatch):
    monkeypatch.setattr(llm, "_anthropic", _client([_raw()]))
    events, emit = recorder()
    out = asyncio.run(feedback.write_feedback("college", "State U", None, "", TRANSCRIPT, thin=False, emit=emit))
    assert out["scores"] is not None
    assert shape(events) == ["notes:active", "screen:review:review:active", "notes:done", "check:active",
                             "screen:review:review", "check:done", "scores:active", "screen:scores:scores:active",
                             "screen:scores:scores", "scores:done"]
    opened_empty(events, "review")
    opened_empty(events, "scores")
    review = events[4]
    assert review["dropped"] == 0 and len(review["notes"]) == 3          # worked, try, habit
    assert {n["quote"] for n in review["notes"]} >= {"a soil science lab I could join"}
    assert review["notes"][0]["question"] == "Why this school?"
    rows = events[8]["rows"]
    assert [r["label"] for r in rows] == ["Specific examples", "Clear structure", "Knows why", "Conversation"]
    assert all(r["score"] == 3 and r["note"] for r in rows)


def test_a_retry_gets_its_own_lines_and_tab(monkeypatch):
    lost = _raw(scores={k: {"score": 9, "reason": "x"} for k in rules.RUBRIC})
    monkeypatch.setattr(llm, "_anthropic", _client([lost, _raw()]))
    events, emit = recorder()
    asyncio.run(feedback.write_feedback("college", "State U", None, "", TRANSCRIPT, thin=False, emit=emit))
    s = shape(events)
    assert s.index("notes-2:active") > s.index("check:done")
    # The retry opens a tab of its own, active, right after its line, then fills it.
    assert s[s.index("notes-2:active") + 1] == "screen:review:review-2:active"
    assert "screen:review:review" in s and "screen:review:review-2" in s and "check-2:done" in s

    assert s[-1] == "scores:done"
    done = [e for e in events if e["type"] == "screen" and e["id"] == "review" and e["status"] == "done"]
    assert done[0]["dropped"] >= 1


def test_thin_and_unreachable_runs_say_so(monkeypatch):
    monkeypatch.setattr(llm, "_anthropic", _client([_raw(scores=None)]))
    events, emit = recorder()
    asyncio.run(feedback.write_feedback("college", "State U", None, "", TRANSCRIPT, thin=True, emit=emit))
    assert shape(events)[-1] == "scores:done"
    assert not any(x.startswith("screen:scores") for x in shape(events))     # thin: no scores tab at all

    monkeypatch.setattr(llm, "_anthropic", _client([RuntimeError("down")]))
    events, emit = recorder()
    assert asyncio.run(feedback.write_feedback("college", "State U", None, "", TRANSCRIPT, thin=False,
                                               emit=emit)) is None
    # The tab opened when the call began, and is closed as failed: never left spinning.
    assert shape(events) == ["notes:active", "screen:review:review:active", "screen:review:review:failed",
                             "notes:failed"]


def test_the_hand_off_sends_nothing_from_the_graph(monkeypatch):
    said = TRANSCRIPT + [{"who": "student", "text": CRISIS}]
    monkeypatch.setattr(llm, "_anthropic", _client([_raw()]))
    events, emit = recorder()
    out = asyncio.run(feedback.write_feedback("college", "State U", None, "", said, thin=False, emit=emit))
    assert out["safety"] is True and events == []

    monkeypatch.setattr(llm, "_anthropic", _client([{"safety": True}]))
    events, emit = recorder()
    out = asyncio.run(feedback.write_feedback("college", "State U", None, "", TRANSCRIPT, thin=False, emit=emit))
    assert out["safety"] is True
    # The tab had opened (empty) before the reply came back; after the flag nothing more is sent.
    assert shape(events) == ["notes:active", "screen:review:review:active", "notes:done"]
    assert opened_empty(events, "review")


# ── The service ───────────────────────────────────────────────────────────────

def test_a_finish_streams_fetch_read_and_done_and_answers_as_before(p):
    mock = started(p)
    p.voice.ended(mock, call(6))
    events, emit = recorder()
    res = run(svc.finish_mock(U, mock["id"], emit))
    assert res["status"] == "done" and set(res) == {"status", "mock", "message", "gave_back", "_new"}
    assert shape(events) == ["fetch:active", "fetch:done", "read:active", "screen:transcript:transcript",
                             "read:done", "done:done"]
    lines = events[3]["lines"]
    assert len(lines) == 12 and lines[0]["speaker"] == "interviewer" and lines[1]["speaker"] == "student"
    assert "robotics club" in lines[1]["text"]

    # Settled: the answer alone, nothing streamed.
    events, emit = recorder()
    again = run(svc.finish_mock(U, mock["id"], emit))
    assert again["status"] == "done" and again["_new"] is False and events == []


def test_a_finish_runs_the_real_graph_on_the_stream(p, monkeypatch):
    monkeypatch.setattr(svc, "write_feedback", feedback.write_feedback)
    raw = {"safety": False,
           "questions": [{"turn": 0, "worked_text": "You named a real club you started.",
                          "worked_quote": "I started the robotics club", "try_text": None, "try_quote": None}],
           "habits": [{"text": "Your answers start with the reason.", "quote": None}],
           "scores": {k: {"score": 3, "reason": "One answer named a real club."} for k in rules.RUBRIC}}
    monkeypatch.setattr(llm, "_anthropic", _client([raw]))
    mock = started(p)
    p.voice.ended(mock, call(6))
    events, emit = recorder()
    res = run(svc.finish_mock(U, mock["id"], emit))
    assert res["status"] == "done"
    assert shape(events) == ["fetch:active", "fetch:done", "read:active", "screen:transcript:transcript",
                             "read:done", "notes:active", "screen:review:review:active", "notes:done", "check:active",
                             "screen:review:review", "check:done", "scores:active", "screen:scores:scores:active",
                             "screen:scores:scores", "scores:done", "done:done"]


def test_a_pending_finish_says_the_call_is_not_ready(p):
    mock = started(p)
    p.voice.ended(mock, call(6), status="in-progress")
    events, emit = recorder()
    assert run(svc.finish_mock(U, mock["id"], emit))["status"] == "pending"
    assert shape(events) == ["fetch:active", "fetch:failed"]


def test_the_hand_off_streams_one_neutral_line_and_no_words(p):
    mock = started(p)
    p.voice.ended(mock, call(5) + [{"who": "student", "text": CRISIS}])
    events, emit = recorder()
    res = run(svc.finish_mock(U, mock["id"], emit))
    assert res["status"] == "handoff"
    assert shape(events) == ["fetch:active", "fetch:done"]
    text = json.dumps(events)
    assert "robotics" not in text and "kill" not in text


def test_feedback_that_fails_streams_the_failure_and_the_retry_reads_again(p):
    mock = started(p)
    p.voice.ended(mock, call(6))
    p.model.answers = [None, GOOD]
    events, emit = recorder()
    res = run(svc.finish_mock(U, mock["id"], emit))
    assert res["status"] == "no_feedback" and shape(events)[-1] == "done:failed"

    events, emit = recorder()
    res = run(svc.retry_feedback(U, mock["id"], emit))
    assert res["status"] == "done"
    assert shape(events) == ["read:active", "screen:transcript:transcript", "read:done", "done:done"]
    assert events[0]["label"] == "Reading your interview again"


# ── The routes ────────────────────────────────────────────────────────────────

def test_the_finish_route_streams_then_answers_exactly_as_before(p, client):
    mock = started(p)
    p.voice.ended(mock, call(6))
    res = client.post(f"/agents/interview/mocks/{mock['id']}/finish")
    assert res.status_code == 200
    events = streamed(res)
    assert [e["type"] for e in events[:-1]] == ["progress", "progress", "progress", "screen", "progress",
                                                 "progress"]
    body = events[-1]
    assert set(body) == {"status", "mock", "message", "gave_back"} and body["status"] == "done"
    assert body["mock"]["id"] == mock["id"] and "user_id" not in body["mock"]

    again = streamed(client.post(f"/agents/interview/mocks/{mock['id']}/finish"))
    assert len(again) == 1 and again[0]["status"] == "done"
    assert [e for e, _ in p.events].count("interview_finished") == 1


def test_refusals_stay_plain_http(p, client):
    assert client.post("/agents/interview/mocks/not-an-id/finish").status_code == 404
    mock = started(p)
    res = client.post(f"/agents/interview/mocks/{mock['id']}/feedback")
    assert res.status_code == 409 and res.json()["detail"]["error"] == "not_retryable"


def test_the_feedback_route_streams_a_retry(p, client):
    mock = started(p)
    p.voice.ended(mock, call(6))
    p.model.answers = [None, GOOD]
    first = final(client.post(f"/agents/interview/mocks/{mock['id']}/finish"))
    assert first["status"] == "no_feedback"
    events = streamed(client.post(f"/agents/interview/mocks/{mock['id']}/feedback"))
    assert events[-1]["status"] == "done" and set(events[-1]) == {"status", "mock", "message", "gave_back"}
    assert any(e.get("kind") == "transcript" for e in events)
    assert [e for e, _ in p.events].count("interview_finished") == 1      # a retry sends no event


def test_an_error_mid_stream_logs_no_message(p, client, monkeypatch, caplog):
    mock = started(p)
    p.voice.ended(mock, call(6))

    async def broken(*a, **kw):
        await kw["emit"]({"type": "progress", "id": "notes", "label": "x", "status": "active"})
        raise ValueError(" ".join(["I started the", "robotics", "club"]))
    monkeypatch.setattr(svc, "_feedback", lambda user_id, row, transcript, thin, emit=None:
                        broken(emit=emit))
    caplog.set_level(logging.INFO)
    body = final(client.post(f"/agents/interview/mocks/{mock['id']}/finish"))
    assert body["status"] == "pending"                                    # finish_mock's own catch
    assert "robotics" not in caplog.text


@pytest.mark.parametrize("path", ["finish", "feedback"])
def test_the_routes_are_private_about_unexpected_errors(p, client, monkeypatch, caplog, path):
    said = " ".join(["I started the", "robotics", "club"])     # not in a source line the traceback prints

    async def boom(*a, **kw):
        raise ValueError(said)
    monkeypatch.setattr(svc, "finish_mock" if path == "finish" else "retry_feedback", boom)
    mock = started(p)
    caplog.set_level(logging.INFO)
    res = client.post(f"/agents/interview/mocks/{mock['id']}/{path}")
    assert res.status_code == 500 and "robotics" not in caplog.text and "ValueError" in caplog.text
