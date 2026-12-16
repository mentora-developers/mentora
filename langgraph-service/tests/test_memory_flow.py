"""
Long-term memory end to end: the real chat summary, the save path and the chat
tool against an in-memory database (tests/fakedb.py), a fake embedding client
(tests/memory_world.py, the `w` fixture in conftest.py) and, where a model is
involved, a scripted reply. Covers what the pure tests in test_memory.py
cannot: what gets saved, what is refused before any embedding, that every
failure degrades to "no memory", and that turning memory off or deleting
everything wins over a save already under way. Run from langgraph-service/:

    python3 -m pytest tests/
"""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

from tests.memory_world import U, V  # noqa: E402  (first: it stubs the Supabase client)

from app.nodes.chat import extract_signals as es  # noqa: E402
from app.nodes.chat import tools  # noqa: E402
from app.nodes.chat.tools import execute_chat_tool  # noqa: E402
from app.nodes.recall import embed, store  # noqa: E402


def run(coro):
    return asyncio.run(coro)


# ── Saving a line: what is kept, what is refused, how it degrades ─────────────

def test_a_chat_line_is_saved_once_and_refusals_cost_nothing(w, monkeypatch):
    async def scenario():
        chromebook = "the python signup screen code wont run on my school chromebook"
        assert await store.remember(U, body=chromebook, source="chat", dedupe_key=store.chat_key(chromebook))
        assert await store.remember(U, body="i work saturdays at my aunt's bakery so weekends are packed",
                                    source="chat", dedupe_key="chat:bakery")
        assert len(w.memories()) == 2
        assert w.memories()[0]["embedding_model"] == "text-embedding-3-small@1536"
        assert len(w.memories()[0]["embedding"]) == 1536
        again = "The python signup screen code   wont run on my school Chromebook"
        assert await store.remember(U, body=again, source="chat", dedupe_key=store.chat_key(again))
        assert len(w.memories()) == 2                                  # the same words keep one copy
        calls = w.emb["calls"]
        assert not await store.remember(U, body="ok thanks", source="chat", dedupe_key="chat:thin")
        assert not await store.remember(U, body="i have been really depressed and i do not know why",
                                        source="chat", dedupe_key="chat:sad")
        assert not await store.remember(U, body="i don’t feel safe at home and i can’t focus",
                                        source="chat", dedupe_key="chat:curly")
        # Only chat lines are kept now: any other source is refused before embedding.
        assert not await store.remember(U, body="tested the whole signup flow with two friends from the club",
                                        source="checkin", dedupe_key="checkin:old")
        assert w.emb["calls"] == calls                                 # refused before any embedding
        n = len(w.memories())

        # Memory off: nothing embedded, nothing kept.
        w.profile["memory_enabled"] = False
        line = "made the club picker work with the python dropdown finally"
        assert not await store.remember(U, body=line, source="chat", dedupe_key=store.chat_key(line))
        assert w.emb["calls"] == calls and len(w.memories()) == n
        w.profile["memory_enabled"] = True

        # No key at all.
        monkeypatch.setattr(embed, "_client", None)
        line = "wrote tests for the signup screen python code this weekend"
        assert not await store.remember(U, body=line, source="chat", dedupe_key=store.chat_key(line))
        assert len(w.memories()) == n
        monkeypatch.setattr(embed, "_client", NS(embeddings=NS(create=w.fake_embed)))

        # An embedding outage, and a reply of the wrong shape: nothing kept, nothing raised.
        w.emb["mode"] = "down"
        line = "moved the signup screen python code onto the school laptop cart"
        assert not await store.remember(U, body=line, source="chat", dedupe_key=store.chat_key(line))
        w.emb["mode"] = "short"
        line = "tried the signup screen python code on the library computer"
        assert not await store.remember(U, body=line, source="chat", dedupe_key=store.chat_key(line))
        assert len(w.memories()) == n
        w.emb["mode"] = "ok"

    run(scenario())


def test_a_slow_embedding_never_holds_up_the_recall_tool(w, monkeypatch):
    async def scenario():
        line = "the python signup screen code wont run on my school chromebook"
        await store.remember(U, body=line, source="chat", dedupe_key=store.chat_key(line))
        monkeypatch.setattr(tools, "RECALL_TOOL_TIMEOUT", 0.05)
        w.emb["delay"] = 0.5
        t0 = asyncio.get_running_loop().time()
        r = await execute_chat_tool(U, "recall_memory", {"query": "signup screen python code on the chromebook"})
        took = asyncio.get_running_loop().time() - t0
        assert r["success"] and r["memories"] == [] and took < 0.5
        w.emb["delay"] = 0.0                    # the same search, unhurried, does find it
        r = await execute_chat_tool(U, "recall_memory", {"query": "signup screen python code on the chromebook"})
        assert r["success"] and "chromebook" in r["memories"][0]["said"]
    run(scenario())


# ── Chat: the summary, the verbatim line and the tool ─────────────────────────

CONVO = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hey"},
         {"role": "user", "content": "i really want a small college, big lectures scare me honestly"},
         {"role": "assistant", "content": "That matters. Let's look."}]


def with_last(text):
    return CONVO[:-2] + [{"role": "user", "content": text}, {"role": "assistant", "content": "Noted."}]


def signals(**over):
    return {"college_thoughts": [], "constraints": [], "essay_material": [], "concerns": [],
            "summary": "Prefers a small college; big lectures worry them.", "sensitive": False, **over}


def test_a_chat_turn_is_kept_only_when_the_model_clears_it(w, monkeypatch):
    result = {"value": None}

    async def fake_json(**_):
        return result["value"]
    monkeypatch.setattr(es, "json_completion", fake_json)

    async def scenario():
        result["value"] = signals()
        await es.extract_signals(U, CONVO)
        assert any(m["body"].startswith("i really want a small college") for m in w.memories(source="chat"))
        assert w.profile["chat_signals"][-1].startswith("Prefers a small college")

        notes, n = list(w.profile["chat_signals"]), len(w.memories())
        turn = with_last("honestly stuff at home is scary and i do not know who to tell")
        result["value"] = signals(summary="Something at home.", sensitive=True)
        await es.extract_signals(U, turn)
        assert w.profile["chat_signals"] == notes and len(w.memories()) == n          # flagged
        result["value"] = {k: v for k, v in signals().items() if k != "sensitive"}
        await es.extract_signals(U, turn)
        assert w.profile["chat_signals"] == notes and len(w.memories()) == n          # flag left out
        result["value"] = None
        await es.extract_signals(U, with_last("my counselor said the application fee waiver needs a form"))
        assert w.profile["chat_signals"] == notes and len(w.memories()) == n          # no answer at all

        w.profile["memory_enabled"] = False
        result["value"] = signals(summary="Asked about deadlines.")
        await es.extract_signals(U, with_last("when are the early action deadlines usually due"))
        assert w.profile["chat_signals"] == notes and len(w.memories()) == n          # memory off
    run(scenario())


def test_the_recall_tool(w):
    async def scenario():
        line = "the python signup screen code wont run on my school chromebook so i used the library computer"
        await store.remember(U, body=line, source="chat", dedupe_key=store.chat_key(line))
        await store.remember(U, body="i work saturdays at my aunt's bakery so weekends are packed",
                             source="chat", dedupe_key="chat:bakery")
        r = await execute_chat_tool(U, "recall_memory", {"query": "problems running the signup code on the chromebook"})
        assert r["success"] and "chromebook" in r["memories"][0]["said"]
        assert all(set(m) == {"said", "where", "when", "days_ago"} for m in r["memories"])
        r = await execute_chat_tool(U, "recall_memory", {"query": "favorite marine biology documentary"})
        assert r["success"] and r["memories"] == [] and "rather than guessing" in r["note"]
        assert (await execute_chat_tool(U, "recall_memory", {"query": "  "}))["success"] is False
        r = await execute_chat_tool(V, "recall_memory", {"query": "problems running the signup code on the chromebook"})
        assert r["success"] and r["memories"] == []                                   # another student
        r = await execute_chat_tool(U, "recall_memory", {"query": "signup screen python code", "limit": 99})
        assert len(r["memories"]) <= 8
        assert (await execute_chat_tool(U, "recall_memory", {"query": "signup screen", "limit": "lots"}))["success"]
    run(scenario())


def test_only_the_newest_memories_are_kept(w, monkeypatch):
    async def scenario():
        monkeypatch.setattr(store, "MEMORY_CAP", 3)
        await store.remember(V, body="first thing i said about the robotics club budget", source="chat", dedupe_key="chat:v1")
        for i in range(4):
            await asyncio.sleep(0.01)
            await store.remember(V, body=f"line number {i} about the robotics club budget and the trip",
                                 source="chat", dedupe_key=f"chat:v{i + 2}")
        kept = sorted(m["dedupe_key"] for m in w.memories(V))
        assert len(kept) == 3 and "chat:v1" not in kept
        await store.remember(U, body="something the other student said about the club trip", source="chat", dedupe_key="chat:u1")
        assert len(w.memories(U)) == 1
    run(scenario())


# ── Off and deleted win over a save already under way ─────────────────────────

def test_turning_memory_off_or_deleting_everything_beats_a_save_in_flight(w, monkeypatch):
    def clear_at(when):
        w.profile["memory_cleared_at"] = when.isoformat()

    async def scenario():
        t0 = datetime.now(timezone.utc)
        line = "i work saturdays at my aunt's bakery so weekends are packed"

        # Memory is switched off after the caller checked it: the write itself refuses.
        w.profile["memory_enabled"] = False
        assert not await store.remember(U, body=line, source="chat", dedupe_key="chat:a", enabled=True, started=t0)
        assert w.memories() == []
        w.profile["memory_enabled"] = True

        # "Delete everything" after the thing was said but before the save landed: it loses.
        clear_at(t0 + timedelta(seconds=1))
        assert not await store.remember(U, body=line, source="chat", dedupe_key="chat:a", enabled=True, started=t0)
        assert w.memories() == []
        # What they say afterwards is kept again.
        assert await store.remember(U, body=line, source="chat", dedupe_key="chat:a", enabled=True,
                                    started=t0 + timedelta(seconds=5))
        assert len(w.memories()) == 1

    run(scenario())

    async def chat_scenario():
        w.profile["memory_cleared_at"] = None
        w.profile["chat_signals"] = ["old note A", "old note B"]
        state = {"value": signals()}

        async def fake_json(**_):
            # While the model is thinking, the student deletes their notes, then everything.
            w.profile["chat_signals"] = []
            if state.get("clear"):
                clear_at(datetime.now(timezone.utc))
            return state["value"]
        monkeypatch.setattr(es, "json_completion", fake_json)

        # Deleted notes stay deleted: the new note lands on the empty list, not on the old two.
        await es.extract_signals(U, CONVO)
        assert w.profile["chat_signals"] == ["Prefers a small college; big lectures worry them."]

        # Everything deleted mid-call: neither the line nor the note is written.
        w.profile["chat_signals"] = ["old note A"]
        n = len(w.memories())
        state["clear"] = True
        await es.extract_signals(U, with_last("i like the idea of a research program near home for the summer"))
        assert w.profile["chat_signals"] == [] and len(w.memories()) == n

    run(chat_scenario())
