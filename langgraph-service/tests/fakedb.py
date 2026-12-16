"""In-memory stand-in for the supabase-py client, for the flow tests.

Implements the query-builder subset the code uses, the unique constraints that
matter (one memory per dedupe key, one first email per address, per canonical
recipient and per sending Gmail address, and the primary keys in KEYS), the
outreach tables' CHECK constraints, interview_mocks' (and its unique
conversation_id), ON DELETE SET NULL for an outreach card, and Python mirrors
of the memory SQL functions (recall_memories through rank.py, and the guarded
saves) and of the agents' budget ones. These are mirrors: they let the Python around the database be
tested, and say nothing about the SQL itself.
"""
import copy
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace as NS

DEFAULTS = {
    "student_activities": {},
    # 20260930_agents_outreach.sql
    "outreach_contacts": {"stage": "to_contact", "created_by": "student", "title": "", "organization": "",
                          "email": None, "email_source_url": None, "purpose": None, "voice": None, "length": None,
                          "student_note": "", "why": "", "subject": "", "body": "", "claims": [], "sources": [],
                          "research": {}, "facts_to_verify": [], "followup_body": "", "notes": "",
                          "follow_up_on": None, "position": 0, "rewrites_used": 0, "followup_drafts_used": 0,
                          "follow_ups_sent": 0, "sent_via": None, "sent_at": None, "last_sent_at": None,
                          "manual_sent_at": None, "gmail_thread_id": None, "message_id_header": None},
    "outreach_tries": {"status": "open", "goal": "", "candidates": [], "pending_question": None, "contact_id": None},
    "outreach_sends": {"contact_id": None, "status": "sending", "gmail_message_id": None, "gmail_thread_id": None,
                       "from_email": None, "to_key": None},
    # 20261113_agents_interview.sql
    "interview_mocks": {"role": None, "details": "", "status": "live", "refund_reason": None, "ended_at": None,
                        "claimed_at": None, "duration_s": None, "student_words": None, "transcript": [],
                        "feedback": None, "scores": None, "feedback_tries": 0},
}
# Columns whose SQL default is now().
NOW_DEFAULTS = {
    "outreach_contacts": ("updated_at",),
    "outreach_tries": ("updated_at",),
    "outreach_sends": ("sent_at",),
    "interview_mocks": ("started_at", "updated_at"),
}
# agent_bump_usage's own list (20260930_agents_outreach.sql).
AGENT_DEV_EMAILS = {"app.mentora.ai@gmail.com", "kwu.1600@gmail.com"}
# Tables whose primary key is not an id column: a duplicate insert is refused,
# and an upsert (without ignore_duplicates) updates the row it conflicts with.
KEYS = {
    "agent_usage": ("user_id", "agent", "kind", "bucket"),
    "google_connections": ("user_id",),
}


def _within(lo, hi):
    return lambda v: isinstance(v, str) and lo <= len(v) <= hi


def _at_most(n):
    return lambda v: v is None or (isinstance(v, str) and len(v) <= n)


def _one_of(*values, nullable=False):
    return lambda v: (nullable and v is None) or v in values


def _email_ok(v):
    import re
    return v is None or (isinstance(v, str) and 3 <= len(v) <= 254
                         and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", v) is not None)


# The CHECK constraints of the outreach tables that a service write could break.
OUTREACH_CHECKS = {
    "outreach_contacts": {
        "stage": _one_of("to_contact", "drafted", "sent", "heard_back", "meeting", "closed"),
        "created_by": _one_of("agent", "student"),
        "name": _within(1, 120), "title": _within(0, 160), "organization": _within(0, 160),
        "email": _email_ok, "email_source_url": _at_most(2000),
        "purpose": _one_of("research", "informational", "internship", "mentorship", nullable=True),
        "voice": _one_of("formal", "warm", "direct", "humble", nullable=True),
        "length": _one_of("brief", "fuller", nullable=True),
        "student_note": _within(0, 300), "why": _within(0, 600), "subject": _within(0, 200),
        "body": _within(0, 4000), "followup_body": _within(0, 1500), "notes": _within(0, 2000),
        "claims": lambda v: isinstance(v, list), "sources": lambda v: isinstance(v, list),
        "research": lambda v: isinstance(v, dict), "facts_to_verify": lambda v: isinstance(v, list),
        "rewrites_used": lambda v: isinstance(v, int) and v >= 0,
        "followup_drafts_used": lambda v: isinstance(v, int) and v >= 0,
        "follow_ups_sent": lambda v: isinstance(v, int) and v >= 0,
        "sent_via": _one_of("gmail", "manual", nullable=True),
        "gmail_thread_id": _at_most(200), "message_id_header": _at_most(300),
    },
    "outreach_tries": {
        "status": _one_of("open", "drafted", "refunded"), "mode": _one_of("person", "goal"),
        "goal": _within(0, 400), "candidates": lambda v: isinstance(v, list), "pending_question": _at_most(300),
    },
    "outreach_sends": {
        "to_email": _within(3, 254), "kind": _one_of("first", "followup"), "status": _one_of("sending", "sent"),
        "gmail_message_id": _at_most(200), "gmail_thread_id": _at_most(200),
        # 20260930_outreach_sends_from.sql
        "from_email": lambda v: v is None or (isinstance(v, str) and 3 <= len(v) <= 254 and v == v.lower()),
        "to_key": lambda v: v is None or (isinstance(v, str) and 3 <= len(v) <= 254),
    },
}


# The CHECK constraints of interview_mocks (20261113_agents_interview.sql).
INTERVIEW_CHECKS = {
    "mode": _one_of("college", "internship"),
    "target": _within(1, 120),
    "role": lambda v: v is None or (isinstance(v, str) and 1 <= len(v) <= 120),
    "details": _within(0, 1500),
    "status": _one_of("live", "scoring", "done", "no_feedback", "refunded"),
    "refund_reason": _one_of("no_call", "too_short", nullable=True),
    "conversation_id": _within(1, 120),
    "duration_s": lambda v: v is None or (isinstance(v, int) and 0 <= v <= 3600),
    "student_words": lambda v: v is None or (isinstance(v, int) and v >= 0),
    "transcript": lambda v: isinstance(v, list),
    "feedback": lambda v: v is None or isinstance(v, dict),
    "scores": lambda v: v is None or isinstance(v, dict),
    "feedback_tries": lambda v: isinstance(v, int) and 0 <= v <= 5,
}


def _instant(value):
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


STOP = {"a", "an", "the", "and", "or", "but", "i", "my", "me", "to", "of", "in", "on", "at", "for", "is", "it",
        "was", "so", "we", "our", "with", "about", "what", "did", "do", "you", "your", "she", "her", "he", "his"}


def crude_lexemes(text):
    """A stand-in for to_tsvector('english'): lowercase words minus stopwords,
    trailing s dropped. Only has to be consistent with itself here."""
    import re
    words = re.findall(r"[a-z0-9']+", (text or "").lower())
    out = []
    for w in words:
        w = w.replace("'", "")
        if w in STOP or len(w) < 2:
            continue
        if len(w) > 3 and w.endswith("s"):
            w = w[:-1]
        if w not in out:
            out.append(w)
    return sorted(out)


class Violation(Exception):
    pass


class FakeDB:
    def __init__(self):
        self.t = {k: [] for k in ["profiles", "student_activities", "student_awards",
                                  "student_courses", "student_test_scores", "student_memories",
                                  "chat_sessions", "agent_usage", "google_connections",
                                  "outreach_contacts", "outreach_tries", "outreach_sends",
                                  "interview_mocks"]}
        self.emails = {}
        self.calls = []

    def from_(self, table):
        return Query(self, table)

    def rpc(self, fn, params):
        return RPC(self, fn, params)

    def same_key(self, table, row):
        """The row that shares row's primary key, for the tables in KEYS."""
        cols = KEYS.get(table)
        if not cols:
            return None
        return next((r for r in self.t[table] if all(str(r.get(c)) == str(row.get(c)) for c in cols)), None)

    # constraint checks
    def check(self, table, row, ignore_id=None):
        rows = [r for r in self.t[table] if r.get("id") != ignore_id]
        if table in KEYS:
            cols = KEYS[table]
            if any(all(str(r.get(c)) == str(row.get(c)) for c in cols) for r in rows):
                raise Violation(f"duplicate key value violates unique constraint {table}_pkey")
        if table == "student_memories":
            if any(r["user_id"] == row["user_id"] and r["dedupe_key"] == row["dedupe_key"] for r in rows):
                raise Violation("duplicate key student_memories_user_id_dedupe_key_key")
            if row.get("source") not in ("chat", "checkin", "followup") or not (1 <= len(row.get("body") or "") <= 500):
                raise Violation("check constraint on student_memories")
            if len(row.get("embedding") or []) != 1536:
                raise Violation("expected 1536 dimensions")
        if table in OUTREACH_CHECKS:
            for col, ok in OUTREACH_CHECKS[table].items():
                if not ok(row.get(col)):
                    raise Violation(f"new row for relation {table} violates check constraint on {col}")
        if table == "interview_mocks":
            for col, ok in INTERVIEW_CHECKS.items():
                if not ok(row.get(col)):
                    raise Violation(f"new row for relation {table} violates check constraint on {col}")
            if row.get("mode") != "college" and row.get("role") is None:
                raise Violation("new row for relation interview_mocks violates check constraint on role")
            if any(r.get("conversation_id") == row.get("conversation_id") for r in rows):
                raise Violation("duplicate key value violates unique constraint interview_mocks_conversation_id_key")
        if table == "outreach_sends" and row.get("kind") == "first":
            firsts = [r for r in rows if r.get("kind") == "first"]
            key = str(row.get("to_email") or "").lower()
            if any(r["user_id"] == row["user_id"] and str(r.get("to_email") or "").lower() == key for r in firsts):
                raise Violation("duplicate key value violates unique constraint outreach_sends_one_first_email")
            to_key = row.get("to_key")
            if to_key is not None:
                if any(r["user_id"] == row["user_id"] and r.get("to_key") == to_key for r in firsts):
                    raise Violation("duplicate key value violates unique constraint outreach_sends_one_first_email_key")
                sender = str(row.get("from_email") or "").lower()
                if sender and any(str(r.get("from_email") or "").lower() == sender and r.get("to_key") == to_key
                                  for r in firsts):
                    raise Violation("duplicate key value violates unique constraint "
                                    "outreach_sends_one_first_email_per_sender")

    def cascade(self, table, deleted):
        if table == "outreach_contacts":
            # ON DELETE SET NULL: the ledgers keep their rows.
            ids = {r["id"] for r in deleted}
            for child in ("outreach_tries", "outreach_sends"):
                for r in self.t[child]:
                    if r.get("contact_id") in ids:
                        r["contact_id"] = None


def _match(row, filters):
    for col, op, val in filters:
        v = row.get(col)
        if op == "eq" and not (str(v) == str(val) if v is not None else val is None):
            return False
        if op == "neq" and str(v) == str(val):
            return False
        if op == "in" and v not in val:
            return False
        if op == "is" and v is not None:
            return False
        if op == "gte" and not (v is not None and v >= val):
            return False
        if op == "lt" and not (v is not None and str(v) < str(val)):
            return False
    return True


class Query:
    def __init__(self, db, table):
        self.db, self.table = db, table
        self.filters, self.orders, self.n = [], [], None
        self.action, self.payload, self.opts = "select", None, {}
        self._single = False

    def select(self, *a, **k):
        return self

    def eq(self, c, v):
        self.filters.append((c, "eq", v)); return self

    def neq(self, c, v):
        self.filters.append((c, "neq", v)); return self

    def in_(self, c, v):
        self.filters.append((c, "in", list(v))); return self

    def is_(self, c, v):
        self.filters.append((c, "is", v)); return self

    def gte(self, c, v):
        self.filters.append((c, "gte", v)); return self

    def lt(self, c, v):
        self.filters.append((c, "lt", v)); return self

    def order(self, c, desc=False, **k):
        self.orders.append((c, desc)); return self

    def limit(self, n):
        self.n = n; return self

    def single(self):
        self._single = True; return self

    def maybe_single(self):
        self._single = "maybe"; return self

    def insert(self, payload, **k):
        self.action, self.payload = "insert", payload; return self

    def upsert(self, payload, on_conflict="", ignore_duplicates=False, **k):
        self.action, self.payload = "upsert", payload
        self.opts = {"on_conflict": on_conflict, "ignore": ignore_duplicates}; return self

    def update(self, payload, **k):
        self.action, self.payload = "update", payload; return self

    def delete(self, **k):
        self.action = "delete"; return self

    def _rows(self):
        return [r for r in self.db.t[self.table] if _match(r, self.filters)]

    def execute(self):
        db, t = self.db, self.table
        db.calls.append((t, self.action))
        if self.action == "select":
            rows = self._rows()
            for c, desc in reversed(self.orders):
                present = sorted([r for r in rows if r.get(c) is not None], key=lambda r: r[c], reverse=desc)
                rows = present + [r for r in rows if r.get(c) is None]
            if self.n is not None:
                rows = rows[: self.n]
            rows = copy.deepcopy(rows)
            if self._single == "maybe":
                return NS(data=rows[0]) if rows else None
            if self._single:
                if len(rows) != 1:
                    raise Exception("single(): expected one row")
                return NS(data=rows[0])
            return NS(data=rows)
        if self.action in ("insert", "upsert"):
            items = self.payload if isinstance(self.payload, list) else [self.payload]
            merged = []
            staged = []
            for item in items:
                if self.action == "upsert" and not self.opts.get("ignore"):
                    existing = db.same_key(t, item)
                    if existing is not None:
                        existing.update(copy.deepcopy(item))
                        merged.append(existing)
                        continue
                row = {**DEFAULTS.get(t, {}), **copy.deepcopy(item)}
                row.setdefault("id", str(uuid.uuid4()))
                row.setdefault("created_at", datetime.now(timezone.utc).isoformat())
                for col in NOW_DEFAULTS.get(t, ()):
                    row.setdefault(col, datetime.now(timezone.utc).isoformat())
                if t == "student_memories":
                    row.setdefault("context", "")
                    row["lexemes"] = crude_lexemes(row.get("context", "") + " " + row.get("body", ""))
                try:
                    db.check(t, row)
                except Violation:
                    if self.action == "upsert" and self.opts.get("ignore"):
                        continue
                    raise
                staged.append(row)
            db.t[t].extend(staged)
            out = copy.deepcopy(merged + staged)
            return NS(data=out)
        if self.action == "update":
            rows = self._rows()
            for r in rows:
                new = {**r, **copy.deepcopy(self.payload)}
                db.check(t, new, ignore_id=r.get("id"))
                r.update(copy.deepcopy(self.payload))
            return NS(data=copy.deepcopy(rows))
        if self.action == "delete":
            rows = self._rows()
            db.t[t] = [r for r in db.t[t] if r not in rows]
            db.cascade(t, rows)
            return NS(data=copy.deepcopy(rows))
        raise AssertionError(self.action)


class RPC:
    def __init__(self, db, fn, params):
        self.db, self.fn, self.p = db, fn, params

    def execute(self):
        self.db.calls.append(("rpc", self.fn))
        return NS(data=getattr(self, "_" + self.fn)(**self.p))

    # ── mirrors of the SQL functions ──
    def _recall_memories(self, p_user_id, p_embedding, p_query, p_limit=5, p_min_similarity=0.30,
                         p_text_min_matches=2, p_rrf_k=60, p_recency_weight=0.10, p_recency_days=45.0,
                         p_exclude_key=None, p_now=None):
        from app.nodes.recall import rank as R
        now = datetime.now(timezone.utc)
        rows = []
        for r in self.db.t["student_memories"]:
            if r["user_id"] != p_user_id:
                continue
            created = datetime.fromisoformat(str(r["created_at"]).replace("Z", "+00:00"))
            rows.append({**r, "created_at": created})
        settings = R.RecallSettings(min_similarity=p_min_similarity, text_min_matches=p_text_min_matches,
                                    rrf_k=p_rrf_k, recency_weight=p_recency_weight, recency_days=p_recency_days)
        got = R.rank(rows, p_embedding, crude_lexemes(p_query), now=now, settings=settings,
                     limit=p_limit, exclude_key=p_exclude_key)
        return [{"id": g["id"], "body": g["body"], "context": g.get("context", ""), "source": g["source"],
                 "created_at": g["created_at"].isoformat(),
                 "similarity": g["similarity"], "matched": g["matched"], "score": g["score"]} for g in got]

    def _guard_ok(self, p_user_id, p_started):
        """The switch and the "cleared since" check the SQL save functions make."""
        prof = next((p for p in self.db.t["profiles"] if p["id"] == p_user_id), None)
        if not prof or prof.get("memory_enabled") is False:
            return None
        cleared = prof.get("memory_cleared_at")
        if cleared and _instant(cleared) > _instant(p_started):
            return None
        return prof

    def _save_student_memories(self, p_user_id, p_rows, p_started, p_keep=1500):
        if self._guard_ok(p_user_id, p_started) is None:
            return False
        rows = []
        for r in p_rows:
            row = {**r, "user_id": p_user_id}
            if row.get("created_at") is None:
                row.pop("created_at", None)
            rows.append(row)
        Query(self.db, "student_memories").upsert(rows, on_conflict="user_id,dedupe_key", ignore_duplicates=True).execute()
        self._prune_student_memories(p_user_id, p_keep)
        return True

    def _append_chat_signal(self, p_user_id, p_note, p_started, p_max=20):
        prof = self._guard_ok(p_user_id, p_started)
        if prof is None:
            return False
        current = prof.get("chat_signals") if isinstance(prof.get("chat_signals"), list) else []
        prof["chat_signals"] = [*current, p_note][-max(1, p_max):]
        return True

    def _prune_student_memories(self, p_user_id, p_keep):
        mine = [r for r in self.db.t["student_memories"] if r["user_id"] == p_user_id]
        mine.sort(key=lambda r: (str(r["created_at"]), r["id"]), reverse=True)
        doomed = {r["id"] for r in mine[max(0, p_keep):]}
        self.db.t["student_memories"] = [r for r in self.db.t["student_memories"] if r["id"] not in doomed]
        return len(doomed)

    def _agent_bump_usage(self, p_user_id, p_agent, p_kind, p_bucket, p_limit):
        if self.db.emails.get(p_user_id) in AGENT_DEV_EMAILS:
            return {"allowed": True, "used": 0, "limit": p_limit}
        rows = self.db.t["agent_usage"]
        row = next((r for r in rows if r["user_id"] == p_user_id and r["agent"] == p_agent
                    and r["kind"] == p_kind and r["bucket"] == p_bucket), None)
        if row is None:
            row = {"user_id": p_user_id, "agent": p_agent, "kind": p_kind, "bucket": p_bucket, "used": 0}
            rows.append(row)
        if row["used"] >= p_limit:
            return {"allowed": False, "used": row["used"], "limit": p_limit}
        row["used"] += 1
        return {"allowed": True, "used": row["used"], "limit": p_limit}

    def _agent_refund_usage(self, p_user_id, p_agent, p_kind, p_bucket):
        for r in self.db.t["agent_usage"]:
            if r["user_id"] == p_user_id and r["agent"] == p_agent and r["kind"] == p_kind and r["bucket"] == p_bucket:
                r["used"] = max(0, r["used"] - 1)
        return None
