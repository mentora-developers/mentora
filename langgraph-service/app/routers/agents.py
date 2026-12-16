"""
Agents endpoints: Beaker the outreach pelican, Talon the opportunity hawk,
Quill the essay owl, Poise the interview heron, and the Gmail connection
every agent shares. Thin on
purpose: parse the request, call the service, map its refusals to HTTP. The
rules live in app/nodes/agents/.

Every route needs a valid Supabase JWT except the OAuth callback, which Google
calls in the student's browser: the signed state it carries says whose
connection it is. The browser sends its time zone in an X-Timezone header,
used only while none is stored.

The long calls (Beaker's find, batch and draft, Talon's find) are Server-Sent
Events: a checklist of progress events, then one final event, then [DONE].
Beaker's batch also sends one card event per pick as it lands or fails
({"type": "card", "event": "card", ...}), before its final event. The work
runs as a task that keeps going if the browser goes away, so a paid find or
draft always ends on the board or refunded. The service stops a run at its
own deadline and gives the unit back ("timed_out"); the stream has a later
one of its own, in case a run ever gets stuck past that. Anything refused
before the work starts (a bad body, nothing left to spend) is a plain HTTP
error instead of a stream.

Quill's review streams the same way (its checklist, the draft and the notes
that held up); a refusal is still a plain HTTP error, and a hand-off before
any call is a stream of one final event. Quill's other calls are plain JSON. An unexpected error on any of its
routes, streamed or not, is logged without the error's message, because that
message can carry a student's essay. Poise's finish and feedback retry
stream too (fetching, reading, notes, scores), its other calls are plain
JSON, and all are private the same way: there the message can carry what a
student said in a mock interview.
"""
import asyncio
import json
import logging
import traceback
from typing import Awaitable, Callable, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, StreamingResponse

from app import config
from app.auth import verify_jwt
from app.nodes.agents import google
from app.nodes.agents.essay import imports as essay_imports
from app.nodes.agents.essay import service as essay
from app.nodes.agents.finder import service as finder
from app.nodes.agents.google import GoogleError
from app.nodes.agents.interview import service as interview
from app.nodes.agents.outreach import service as svc
from app.nodes.agents.outreach.service import AgentError
from app.posthog_client import posthog_client

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/agents", tags=["agents"])

# A comment line this often keeps idle-connection timeouts (Render's proxy,
# the browser) from cutting a long search off.
PING_EVERY = 10.0
SERVER_ERROR = "Something went wrong. Try again."
# The stream's own deadline: past the service's (which gives the try back), so
# it only fires if a run is stuck somewhere the service's cannot reach.
STREAM_GRACE = 30.0
TIMED_OUT = "Beaker took too long on this one and stopped."

# The running find, batch, draft and review tasks. A bare create_task can be
# garbage collected mid-flight, and these must finish even after the browser
# leaves.
_TASKS: set[asyncio.Task] = set()
_END = object()


def _tz(raw: Request) -> Optional[str]:
    return raw.headers.get("x-timezone")


async def _body(raw: Request) -> dict:
    try:
        data = await raw.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _track(user_id: str, event: str, **props) -> None:
    try:
        posthog_client.capture(event, distinct_id=user_id, properties=props)
    except Exception:
        pass


def _refusal(exc: AgentError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail={"error": exc.code, "message": exc.message})


def _server_error() -> HTTPException:
    return HTTPException(status_code=500, detail={"error": "server_error", "message": SERVER_ERROR})


async def _run(user_id: str, label: str, call: Callable[[], Awaitable], *, private: bool = False):
    """Await the service, turning its refusals into HTTP errors the page can
    show. The service puts its blocking database calls on worker threads.

    private: log an unexpected error by its type and where it was raised,
    never its message. Quill's routes use it: a database or parsing error can
    quote the row or the text it choked on, and there that is an essay."""
    try:
        return await call()
    except AgentError as exc:
        raise _refusal(exc)
    except HTTPException:
        raise
    except Exception as exc:
        if private:
            where = "".join(traceback.format_tb(exc.__traceback__))
            logger.error(f"[agents] {label} failed for {user_id}: {type(exc).__name__}\n{where}")
        else:
            logger.exception(f"[agents] {label} failed for {user_id}")
        raise _server_error()


def _where(exc: BaseException) -> str:
    """An error by its type and where it was raised, never its message (which
    can quote an essay or a transcript)."""
    return f"{type(exc).__name__}\n" + "".join(traceback.format_tb(exc.__traceback__))


def _frame(event: dict) -> str:
    return "data: " + json.dumps(event) + "\n\n"


async def _sse(user_id: str, label: str, work: Callable[[Callable], Awaitable[dict]], *,
               deadline: Optional[float] = None, timed_out: Optional[str] = None, event: str = "outreach",
               props: Optional[dict] = None, private: bool = False,
               track: Optional[Callable[[dict], Optional[dict]]] = None) -> StreamingResponse:
    """Run `work(emit)` as a background task and stream what it emits.

    Until its first event the request can still fail as plain HTTP: a refusal
    raised before then (validation, nothing left to spend, busy) becomes the
    matching status. After it, every outcome is a final event in the stream.

    deadline is the service's own run deadline (Beaker's when not given; read
    at call time), timed_out the message if the stream's later one fires, and
    event the agent's PostHog prefix ("outreach_find", "finder_find"),
    sent with `props` and the result.

    private: log an unexpected error by its type and where it was raised,
    never its message (as `_run`'s private). track: given the final event,
    the PostHog props to send, or None to send no event at all (a hand-off);
    when not given, `props` and the result are sent as above."""
    run_deadline = svc.RUN_DEADLINE if deadline is None else deadline
    late = TIMED_OUT if timed_out is None else timed_out
    queue: asyncio.Queue = asyncio.Queue()
    started = asyncio.Event()

    async def emit(item: dict) -> None:
        started.set()
        queue.put_nowait(item)

    async def job() -> dict:
        try:
            final = await asyncio.wait_for(work(emit), run_deadline + STREAM_GRACE)
        except asyncio.TimeoutError:
            if not started.is_set():
                raise
            logger.error(f"[agents] {label} for {user_id} ran past the stream's deadline")
            final = {"type": "error", "error": "timed_out", "message": late, "refunded": False}
        except AgentError as exc:
            if not started.is_set():
                raise
            final = {"type": "error", "error": exc.code, "message": exc.message, "refunded": False}
        except Exception as exc:
            if not started.is_set():
                raise
            if private:
                logger.error(f"[agents] {label} failed for {user_id} after it started: {_where(exc)}")
            else:
                logger.exception(f"[agents] {label} failed for {user_id} after it started")
            final = {"type": "error", "error": "server_error", "message": SERVER_ERROR, "refunded": False}
        queue.put_nowait(final)
        queue.put_nowait(_END)
        kind = final.get("type") if isinstance(final, dict) else None
        if track is not None:
            try:
                sent = track(final)
            except Exception:
                sent = None
            if sent is not None:
                _track(user_id, f"{event}_{label}", **sent)
        else:
            _track(user_id, f"{event}_{label}",
                   **{**(props or {}), "result": kind if kind != "error" else final.get("error")})
        return final

    task = asyncio.get_running_loop().create_task(job())
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)

    waiter = asyncio.ensure_future(started.wait())
    try:
        await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        waiter.cancel()
    if task.done() and task.cancelled():
        raise _server_error()
    if task.done() and task.exception() is not None:
        exc = task.exception()
        if isinstance(exc, AgentError):
            raise _refusal(exc)
        if private:
            logger.error(f"[agents] {label} failed for {user_id}: {_where(exc)}")
        else:
            logger.error(f"[agents] {label} failed for {user_id}: {type(exc).__name__}: {exc}")
        raise _server_error()

    async def stream():
        while True:
            try:
                item = await asyncio.wait_for(queue.get(), timeout=PING_EVERY)
            except asyncio.TimeoutError:
                yield ": ping\n\n"
                continue
            if item is _END:
                break
            yield _frame(item)
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


# ── Beaker ────────────────────────────────────────────────────────────────────

@router.get("/outreach/status")
async def outreach_status(raw: Request, user_id: str = Depends(verify_jwt)):
    return await _run(user_id, "status", lambda: svc.status(user_id, _tz(raw)))


# The goal and the picks never go to PostHog: only how many were picked.

@router.post("/outreach/find")
async def outreach_find(raw: Request, user_id: str = Depends(verify_jwt)):
    body = await _body(raw)
    return await _sse(user_id, "find", lambda emit: svc.find(user_id, body, emit), deadline=svc.FIND_DEADLINE)


@router.get("/outreach/finds/{find_id}")
async def outreach_get_find(find_id: str, user_id: str = Depends(verify_jwt)):
    return await _run(user_id, "get_find", lambda: svc.get_find(user_id, find_id))


@router.post("/outreach/finds/{find_id}/draft")
async def outreach_draft_batch(find_id: str, raw: Request, user_id: str = Depends(verify_jwt)):
    body = await _body(raw)
    picks = body.get("picks")
    return await _sse(user_id, "batch", lambda emit: svc.draft_batch(user_id, find_id, body, emit),
                      deadline=svc.BATCH_DEADLINE, props={"picks": len(picks) if isinstance(picks, list) else 0})


@router.post("/outreach/draft")
async def outreach_draft(raw: Request, user_id: str = Depends(verify_jwt)):
    body = await _body(raw)
    return await _sse(user_id, "draft", lambda emit: svc.draft(user_id, body, emit))


@router.post("/outreach/contacts/{contact_id}/rewrite")
async def outreach_rewrite(contact_id: str, raw: Request, user_id: str = Depends(verify_jwt)):
    body = await _body(raw)
    result = await _run(user_id, "rewrite", lambda: svc.rewrite(user_id, contact_id, body, _tz(raw)))
    _track(user_id, "outreach_rewrite", style=body.get("style"))
    return result


@router.post("/outreach/contacts/{contact_id}/followup")
async def outreach_followup(contact_id: str, raw: Request, user_id: str = Depends(verify_jwt)):
    result = await _run(user_id, "followup", lambda: svc.followup(user_id, contact_id, _tz(raw)))
    _track(user_id, "outreach_followup_drafted")
    return result


@router.post("/outreach/contacts/{contact_id}/send")
async def outreach_send(contact_id: str, raw: Request, user_id: str = Depends(verify_jwt)):
    body = await _body(raw)
    result = await _run(user_id, "send", lambda: svc.send(user_id, contact_id, body, _tz(raw)))
    _track(user_id, "outreach_sent", kind=body.get("kind"))
    return result


# ── Talon ─────────────────────────────────────────────────────────────────────
# The brief never goes to PostHog: only the lane, and only when it is a real one.

@router.get("/finder/status")
async def finder_status(raw: Request, user_id: str = Depends(verify_jwt)):
    return await _run(user_id, "finder_status", lambda: finder.status(user_id, _tz(raw)))


@router.post("/finder/find")
async def finder_find(raw: Request, user_id: str = Depends(verify_jwt)):
    body = await _body(raw)
    lane = body.get("lane") if body.get("lane") in ("scholarship", "activity") else None
    return await _sse(user_id, "find", lambda emit: finder.find(user_id, body, emit),
                      deadline=finder.RUN_DEADLINE, timed_out=finder.TIMED_OUT, event="finder",
                      props={"lane": lane})


@router.post("/finder/items/{item_id}/recheck")
async def finder_recheck(item_id: str, raw: Request, user_id: str = Depends(verify_jwt)):
    result = await _run(user_id, "finder_recheck", lambda: finder.recheck(user_id, item_id, _tz(raw)))
    _track(user_id, "finder_recheck", gone=bool(result.get("gone")), changed=len(result.get("changed") or []))
    return result


# ── Quill ─────────────────────────────────────────────────────────────────────
# Nothing a student wrote goes to PostHog: only the kind of essay, counts and
# how a call ended. Never a title, a prompt, a draft, a note or an answer.
# A review or a brainstorm turn that ended in the hand-off (the writing said
# the student is in danger now) sends no event at all: a hand-off leaves no
# record anywhere, and an event carries the student's id.

@router.get("/essay/status")
async def essay_status(raw: Request, user_id: str = Depends(verify_jwt)):
    return await _run(user_id, "essay_status", lambda: essay.status(user_id, _tz(raw)), private=True)


@router.post("/essay/essays")
async def essay_create(raw: Request, user_id: str = Depends(verify_jwt)):
    body = await _body(raw)
    result = await _run(user_id, "essay_create", lambda: essay.create_essay(user_id, body), private=True)
    _track(user_id, "essay_created", kind=(result.get("essay") or {}).get("kind"))
    return result


@router.post("/essay/essays/{essay_id}/versions")
async def essay_save_version(essay_id: str, user_id: str = Depends(verify_jwt)):
    return await _run(user_id, "essay_version", lambda: essay.save_version(user_id, essay_id), private=True)


def _review_event(final: dict) -> Optional[dict]:
    """What PostHog hears of a review: that one landed, and how many notes.
    Nothing for a hand-off (no record anywhere) or a review that did not land,
    as before the review streamed."""
    if not isinstance(final, dict) or final.get("type") != "review":
        return None
    return {"result": "review", "notes": len((final.get("review") or {}).get("notes") or [])}


@router.post("/essay/essays/{essay_id}/review")
async def essay_review(essay_id: str, user_id: str = Depends(verify_jwt)):
    """SSE. Quill's checklist and screen (the draft, then the notes that held
    up), then the final event: exactly what essay.review returns. Every
    refusal comes before the first event, so it is still a plain HTTP error;
    a hand-off before any call sends no event but the final one."""
    return await _sse(user_id, "review", lambda emit: essay.review(user_id, essay_id, emit),
                      deadline=essay.REVIEW_RUN_DEADLINE, timed_out=essay.TIMED_OUT, event="essay",
                      private=True, track=_review_event)


@router.post("/essay/topics/find")
async def essay_find_topics(user_id: str = Depends(verify_jwt)):
    result = await _run(user_id, "essay_topics", lambda: essay.find_topics(user_id), private=True)
    _track(user_id, "essay_topics_found", count=len(result.get("topics") or []))
    return result


@router.post("/essay/talk")
async def essay_talk(raw: Request, user_id: str = Depends(verify_jwt)):
    body = await _body(raw)
    result = await _run(user_id, "essay_talk", lambda: essay.talk(user_id, body), private=True)
    if not result.get("handoff"):
        _track(user_id, "essay_talk_turn", done=bool(result.get("done")))
    return result


@router.post("/essay/import/google")
async def essay_import_google(raw: Request, user_id: str = Depends(verify_jwt)):
    body = await _body(raw)
    result = await _run(user_id, "essay_import", lambda: essay_imports.open_google_doc(user_id, body), private=True)
    _track(user_id, "essay_doc_opened", source="google")
    return result


# ── Poise ─────────────────────────────────────────────────────────────────────
# Nothing a student said or typed goes to PostHog: only the mode, how a mock
# ended, whether it was scored and how long it ran. Never a target, a role,
# details, a transcript line or a note. A mock that ended in the hand-off (the
# student said they are in danger now) sends no event at all, and neither does
# a finish that only found the mock still running or already settled: the
# event is sent once, by the request that settled it.

def _minutes(mock) -> int:
    seconds = (mock or {}).get("duration_s")
    return round(seconds / 60) if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) else 0


@router.get("/interview/status")
async def interview_status(user_id: str = Depends(verify_jwt)):
    return await _run(user_id, "interview_status", lambda: interview.status(user_id), private=True)


@router.post("/interview/mocks")
async def interview_start(raw: Request, user_id: str = Depends(verify_jwt)):
    body = await _body(raw)
    result = await _run(user_id, "interview_start", lambda: interview.start_mock(user_id, body), private=True)
    _track(user_id, "interview_started", mode=(result.get("mock") or {}).get("mode"))
    return result


# finish and feedback stream (_sse): Poise's checklist and screen while it
# fetches, reads and writes its notes, then one final event that is exactly
# the JSON these routes answered before ({"status", "mock", "message",
# "gave_back"}, with no "type"), then [DONE]. A refusal (not found, not
# retryable, busy) is still a plain HTTP error: nothing is sent before it. A
# settled or pending mock sends its answer alone. The only analytics event is
# interview_finished, sent from inside the work (it needs "_new", which never
# leaves), so _sse's own is switched off.

def _no_event(final) -> None:
    return None


@router.post("/interview/mocks/{mock_id}/finish")
async def interview_finish(mock_id: str, user_id: str = Depends(verify_jwt)):
    async def work(emit) -> dict:
        result = await interview.finish_mock(user_id, mock_id, emit)
        new = bool(result.pop("_new", False))
        state = result.get("status")
        if new and state in ("done", "no_feedback", "refunded"):
            mock = result.get("mock") or {}
            _track(user_id, "interview_finished", status=state, scored=bool(mock.get("scores")),
                   minutes=_minutes(mock))
        return result
    return await _sse(user_id, "interview_finish", work, deadline=interview.FINISH_DEADLINE,
                      timed_out=interview.TIMED_OUT, private=True, track=_no_event)


@router.post("/interview/mocks/{mock_id}/feedback")
async def interview_feedback(mock_id: str, user_id: str = Depends(verify_jwt)):
    async def work(emit) -> dict:
        result = await interview.retry_feedback(user_id, mock_id, emit)
        result.pop("_new", None)
        return result
    return await _sse(user_id, "interview_feedback", work, deadline=interview.FINISH_DEADLINE,
                      timed_out=interview.TIMED_OUT, private=True, track=_no_event)


# ── Gmail ─────────────────────────────────────────────────────────────────────

@router.get("/google/status")
async def google_status(user_id: str = Depends(verify_jwt)):
    return await _run(user_id, "google_status", lambda: svc.gmail_status(user_id))


@router.post("/google/connect")
async def google_connect(raw: Request, user_id: str = Depends(verify_jwt)):
    body = await _body(raw)
    if not google.is_configured():
        raise HTTPException(status_code=503, detail={"error": "not_configured",
                                                     "message": google.MESSAGES["not_configured"]})
    try:
        state = google.make_state(user_id, body.get("return_to"))
        url = google.auth_url(state, google.redirect_uri(str(raw.base_url)))
    except GoogleError as exc:
        status = 503 if exc.code == "not_configured" else 500
        raise HTTPException(status_code=status, detail={"error": exc.code, "message": exc.message})
    return {"url": url}


def _back_to_app(return_to: str, outcome: str, code: str = "") -> RedirectResponse:
    """Back to the page the student connected from, saying how it went. A
    "confirm" carries the one-time code the page finishes the connection with."""
    path = google.safe_return_to(return_to)
    extra = f"&code={code}" if code else ""
    return RedirectResponse(f"{config.APP_URL}{path}?gmail={outcome}{extra}", status_code=302,
                            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


@router.get("/google/connect/callback")
async def google_callback(raw: Request, code: str = "", state: str = "", error: str = ""):
    """Google sends the student's browser here after the consent screen. No
    JWT: the state (encrypted, ten minutes) says who started the connect. The
    connection is only held here; the signed-in page confirms it (/google/finish)."""
    return_to = google.DEFAULT_RETURN_TO
    try:
        user_id, return_to = google.read_state(state)
    except GoogleError:
        return _back_to_app(return_to, "error")
    if error:
        # access_denied: the student pressed Cancel on Google's screen.
        return _back_to_app(return_to, "denied" if error == "access_denied" else "error")
    try:
        got = await google.exchange_code(code, google.redirect_uri(str(raw.base_url)))
        held = google.hold_pending(user_id, got["email"], got["scope"], got["refresh_token"])
    except GoogleError as exc:
        # scope_missing: they left "Send email on your behalf" unticked. Its own
        # outcome, so the page can say which box to tick rather than "cancelled".
        return _back_to_app(return_to, "no_send" if exc.code == "scope_missing" else "error")
    except Exception as exc:
        logger.error(f"[agents] saving the Gmail connection failed for {user_id}: {type(exc).__name__}")
        return _back_to_app(return_to, "error")
    return _back_to_app(return_to, "confirm", held)


@router.post("/google/finish")
async def google_finish(raw: Request, user_id: str = Depends(verify_jwt)):
    """Save the connection Google just granted, if this signed-in student is the
    one who started it."""
    body = await _body(raw)
    try:
        result = await google.finish(user_id, body.get("code"))
    except GoogleError as exc:
        status = {"expired": 410, "wrong_account": 403}.get(exc.code, 500)
        raise HTTPException(status_code=status, detail={"error": exc.code, "message": exc.message})
    except Exception as exc:
        logger.error(f"[agents] saving the Gmail connection failed for {user_id}: {type(exc).__name__}")
        raise HTTPException(status_code=500, detail={"error": "server_error",
                                                     "message": "Could not save your Gmail connection. Connect again."})
    _track(user_id, "gmail_connected")
    return result


@router.post("/google/disconnect")
async def google_disconnect(user_id: str = Depends(verify_jwt)):
    try:
        await google.disconnect(user_id)
    except Exception as exc:
        logger.error(f"[agents] disconnecting Gmail failed for {user_id}: {type(exc).__name__}")
        raise HTTPException(status_code=500, detail={"error": "server_error",
                                                     "message": "Could not disconnect Gmail. Try again."})
    _track(user_id, "gmail_disconnected")
    return {"connected": False}
