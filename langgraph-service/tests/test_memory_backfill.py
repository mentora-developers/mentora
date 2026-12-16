"""
scripts/backfill_memories.py: the one-off import of what students said before
memory existed. It has no model check, so these tests pin the rules that keep it
safe: nothing from after the ship date, nothing the advisor treated as a crisis,
nothing the wider keyword screen doubts, and no student imported twice (which is
also what stops a deleted memory coming back). Run from langgraph-service/:

    python3 -m pytest tests/
"""
import contextlib
import io
import os
import runpy
import sys

import pytest

from app.nodes.recall import embed

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts", "backfill_memories.py")
U, V, W = "u-1", "v-1", "w-1"
OLD = "2026-09-24T06:11:05+00:00"


def run_script(*argv):
    sys.argv = ["backfill_memories.py", *argv]
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        try:
            runpy.run_path(SCRIPT, run_name="__main__")
        except SystemExit as exc:
            print(f"exit: {exc}")
    return out.getvalue()


def session(sid, uid, when, *messages):
    return {"id": sid, "user_id": uid, "created_at": when, "messages": [
        {"role": role, "content": text, "created_at": when} for role, text in messages]}


@pytest.fixture
def world(w):
    db = w.db
    db.t["profiles"] = [{"id": U, "memory_enabled": True, "memory_backfilled_at": None},
                        {"id": V, "memory_enabled": False, "memory_backfilled_at": None},
                        {"id": W, "memory_enabled": True, "memory_backfilled_at": "2026-09-29T10:00:00+00:00"}]
    db.t["chat_sessions"] += [
        session("s1", U, "2026-07-23T03:21:29+00:00", ("user", "hi"),
                ("assistant", "Hello! What's on your mind about applications today?"),
                ("user", "i work saturdays at my aunt's bakery so weekends are hard"),
                ("user", "i work saturdays at my aunt's bakery so weekends are hard"),
                ("user", "i have been so depressed about the whole process lately")),
        session("s2", U, "2026-09-29T09:00:00+00:00",
                ("user", "this line came after memory shipped so it is live territory")),
        session("s3", W, "2026-08-01T00:00:00+00:00", ("user", "a student who already cleared everything said this")),
        session("s5", U, OLD, ("user", "found two schools missing from the county data for my stats project today"),
                ("user", "sent it but my dad hits me when i am on the laptop late"),
                # only the wider screen the backfill uses catches this one
                ("user", "honestly everything is falling apart right now and school is a mess")),
        session("s6", V, OLD, ("user", "someone with memory off wrote a long line here in chat")),
        session("s4", U, "2026-08-02T00:00:00+00:00",
                ("user", "i am not sure which of these two schools has the better engineering program"),
                ("assistant", "If anything you said feels heavier than applications, please talk to a trusted adult."),
                ("user", "thanks that is a lot to think about for the essay this month")),
    ]
    return w


def test_a_dry_run_reports_and_writes_nothing(world):
    out = run_script("--dry-run")
    assert not world.db.t["student_memories"] and world.emb["calls"] == 0
    assert "1 student(s)" in out and U in out and V not in out and W not in out
    assert "2 chat lines to keep" in out and "crisis hand-offs skipped whole" in out


def test_the_import_keeps_only_what_is_safe_and_old_enough(world):
    run_script()
    kept = world.db.t["student_memories"]
    assert all(m["source"] == "chat" and m["dedupe_key"].startswith("chat:") for m in kept)
    by_day = sorted(kept, key=lambda m: m["created_at"])
    assert len(kept) == 2 and "bakery" in by_day[0]["body"] and by_day[0]["created_at"].startswith("2026-07-23")
    assert "county data" in by_day[1]["body"] and by_day[1]["created_at"].startswith("2026-09-24T06:11:05")
    assert world.emb["calls"] == 1                                                        # one batch
    text = " ".join(m["body"] for m in kept)
    for left_out in ("dad hits me", "falling apart", "depressed", "live territory", "memory off", "cleared everything",
                     "engineering program", "essay this month"):
        assert left_out not in text, left_out
    assert world.db.t["profiles"][0]["memory_backfilled_at"]
    assert world.db.t["profiles"][1]["memory_backfilled_at"] is None
    assert world.db.t["profiles"][2]["memory_backfilled_at"] == "2026-09-29T10:00:00+00:00"


def test_a_student_is_never_imported_twice_so_deleted_memories_stay_deleted(world):
    run_script()
    n, calls = len(world.db.t["student_memories"]), world.emb["calls"]
    world.db.t["student_memories"] = [m for m in world.db.t["student_memories"] if "county data" not in m["body"]]
    out = run_script()
    assert "0 student(s)" in out and len(world.db.t["student_memories"]) == n - 1 and world.emb["calls"] == calls


def test_the_cutoff_cannot_move_later_and_a_key_is_needed(world, monkeypatch):
    out = run_script("--before", "2026-10-05T00:00:00+00:00")
    assert "must be a time no later than" in out and not world.db.t["student_memories"]
    monkeypatch.setattr(embed, "_client", None)
    assert "OPENAI_API_KEY is not set" in run_script()
    assert "1 student(s)" in run_script("--dry-run")           # a preview needs no key
