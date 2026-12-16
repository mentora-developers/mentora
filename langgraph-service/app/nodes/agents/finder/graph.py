"""
Talon's find as a LangGraph: the same fixed steps research.py always ran, one
node each, plus one more look when the first finds nothing usable.

    START -> queries -> search -> read -> check -> fit -> END
                ^                   |        |
                +-------------------+--------+   (once: nothing usable)

Not a model-driven loop: code decides every step, so a find costs what it
always did (three searches, at most eight pages read, one extract call, one
fit call). The only branch is the look again. When the pages a look found give
nothing the student could use (no new results, none would open, nothing
checkable, or every listing left out), queries runs once more with the reason
and the searches already tried, and the new searches skip the pages already
read. It is bounded by MAX_LOOKS and by research.SEARCHES_PER_FIND, the web
searches one paid search unit covers, and it is skipped once the find has run
LOOK_AGAIN_BEFORE seconds, so the service's deadline is not spent on it. The
first look's checklist lines and screen tabs keep their ids; the second
look's get new ones, so nothing the student watched is overwritten.

research.py keeps the helpers and the judge (_check_all, which runs
rules.check_listing on every entry, and rules.rank); its find_listings runs
this graph, so the service is unchanged.

Every key passed between nodes is declared on FindState (LangGraph drops
undeclared ones). The progress stream travels in config["configurable"], so
nothing here needs a checkpointer. Privacy is research.py's: the brief, the
searches and the reason are never logged; log lines carry counts.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timezone
from typing import Any, Optional, TypedDict

from langgraph.graph import END, START, StateGraph

from app import search_pool
from app.llm import ModelUnavailable, search_completion, tool_completion
from app.models import FINDER_EXTRACT_MODEL, FINDER_FALLBACK_MODEL, FINDER_FIT_MODEL, FINDER_QUERIES_MODEL
from app.nodes.agents import screen
from app.nodes.agents.finder import prompts, research, rules
from app.nodes.agents.finder.research import (
    FALLBACK_SEARCHES, FETCH_AT_ONCE, FINDER_BLOCKED, FIT_CHARS, FALLBACK_WANT_CHARS, MAX_DROPPED, MAX_FETCHES,
    MAX_RECORD_ITEMS, PAGE_PROMPT_CHARS, PAGES_PER_SITE, PAGES_READ, QUERY_COUNT, QUERY_MIN_WORDS, RESULTS_KEPT,
    SEARCHES_PER_FIND, _blocked, _clean_query, _fallback_queries, _found_label, _plural, _student_names, _title_key,
    _usable,
)
from app.nodes.agents.outreach import pages
from app.nodes.agents.outreach.research import Emit, _SearchLines, progress_line, research_record
from app.nodes.common import clean_text

logger = logging.getLogger(__name__)

MAX_LOOKS = 2                       # the first look and one more
LOOK_AGAIN_BEFORE = 70.0            # seconds into the find; the service stops it at 150
SEARCH_LINES_PER_LOOK = QUERY_COUNT + FALLBACK_SEARCHES + 1     # search-<n> ids one look may use
REASON_CHARS = 400


class FindState(TypedDict, total=False):
    # Given by find_listings
    brief: dict
    lane: str
    record_text: str
    record_items: list
    known: set                # canonical URLs on the student's board
    today: date
    started: datetime
    # One look
    looks: int                # looks begun so far (1, then 2)
    queries: list             # this look's searches
    results: Optional[list]   # this look's new results; None when no search could run
    read: list                # this look's pages (pages.Page)
    # Across looks
    searches: int             # web searches run so far, held to SEARCHES_PER_FIND
    used_queries: list        # every search run, so the look again does not repeat one
    looked_at: set            # canonical URLs already put to read, skipped by the look again
    results_seen: int
    pages_read: int
    checked: int
    kept: list
    dropped: list
    already: set              # canonical URLs found that were already on the board
    retry_note: str           # why the last look gave nothing usable
    failed: bool              # no search could run, or no model could read the pages: None
    result: Any


def _ctx(config) -> dict:
    return (config or {}).get("configurable", {}).get("talon", {})


def _line(base: str, looks: int) -> str:
    return base if looks <= 1 else f"{base}-{looks}"


# ── The searches ─────────────────────────────────────────────────────────────

async def _write_queries(brief: dict, today: date, names: list[str], *, reason: str = "",
                         tried: Optional[list[str]] = None) -> list[str]:
    got = await research._ask(label="finder_queries",
                              prompt=prompts.queries_prompt(brief, today, reason=reason, tried=tried),
                              tool=prompts.QUERIES_TOOL, max_tokens=400, openai_model=FINDER_QUERIES_MODEL,
                              expect="queries")
    taken = {q.lower() for q in (tried or [])}
    queries: list[str] = []
    for value in (got or {}).get("queries", []):
        query = _clean_query(value, names)
        if (len(query.split()) >= QUERY_MIN_WORDS and query.lower() not in {q.lower() for q in queries}
                and query.lower() not in taken):
            queries.append(query)
        if len(queries) == QUERY_COUNT:
            break
    for value in _fallback_queries(brief, today):
        if len(queries) == QUERY_COUNT:
            break
        query = _clean_query(value, names)
        if query and query.lower() not in {q.lower() for q in queries} and query.lower() not in taken:
            queries.append(query)
    return queries


async def _tavily(queries: list[str], emit: Optional[Emit], first: int = 1) -> Optional[list[list[dict]]]:
    """Each query's results, run at once. None when not one search went
    through, so the caller can fall back."""
    async def one(n: int, query: str) -> Optional[list[dict]]:
        line = f"search-{n}"
        await progress_line(emit, line, f"Searching: {clean_text(query, 55)}", "active")
        await screen.search(emit, line, query)
        try:
            found = await search_pool.tavily.web_search(query, blocked=FINDER_BLOCKED)
        except search_pool.SearchUnavailable:
            await progress_line(emit, line, "That search did not go through", "failed")
            await screen.search(emit, line, query, [], status="failed")
            return None
        await progress_line(emit, line, _found_label(found), "done")
        await screen.search(emit, line, query, found, status="done")
        return found

    got = await asyncio.gather(*[one(n, q) for n, q in enumerate(queries, start=first)])
    if all(g is None for g in got):
        return None
    return [g for g in got if g is not None]


def _interleave(lists: list[list[dict]]) -> list[dict]:
    """Each search's first result, then each one's second, and so on, so every
    search's best pages are near the front."""
    out: list[dict] = []
    for i in range(max((len(x) for x in lists), default=0)):
        out.extend(x[i] for x in lists if i < len(x))
    return out


async def _anthropic_search(queries: list[str], *, lane: str, today: date, emit: Optional[Emit],
                            first: int) -> Optional[list[dict]]:
    """Results from Anthropic's web search tool, kept only when the search
    really returned them. None when it could not search."""
    lines = _SearchLines(emit, first=first)
    await lines.start()
    try:
        raw, found, stats = await search_completion(
            model=FINDER_FALLBACK_MODEL, prompt=prompts.search_prompt(lane=lane, queries=queries, today=today),
            submit_tool=prompts.SEARCH_TOOL, max_tokens=4000, label="finder_search",
            max_searches=FALLBACK_SEARCHES, blocked_domains=FINDER_BLOCKED, on_event=lines.on_event)
    except ModelUnavailable as exc:
        logger.warning(f"[finder] Anthropic's web search is unavailable: {type(exc).__name__}")
        await lines.finish()
        return None
    await lines.finish()
    # "Nothing found" is honest only when a search ran and came back.
    if not found and not (stats.get("searches", 0) > 0 and stats.get("errors", 0) == 0):
        logger.warning(f"[finder] no search ran cleanly: {stats}")
        return None
    out: list[dict] = []
    seen: set[str] = set()
    submitted = raw.get("results") if isinstance(raw, dict) and isinstance(raw.get("results"), list) else []
    for item in submitted:
        url = item.get("url").strip() if isinstance(item, dict) and isinstance(item.get("url"), str) else ""
        if url in found and url not in seen:
            seen.add(url)
            out.append({"title": clean_text(item.get("title"), 160), "url": url, "snippet": ""})
    if not out:                         # the model submitted nothing usable: the search's own results
        out = [{"title": "", "url": u, "snippet": ""} for u in sorted(found)]
    return out


async def _search(queries: list[str], *, lane: str, today: date, known: set[str], already: set[str],
                  emit: Optional[Emit], first: int = 1, skip: frozenset = frozenset()) -> Optional[list[dict]]:
    """Up to RESULTS_KEPT new results ({title, url, canonical, aggregator}),
    or None when no search could run. A result already on the board goes into
    `already` instead; one in `skip` (read by an earlier look) is left out."""
    results = None
    first_line = first
    if search_pool.tavily.configured():
        lists = await _tavily(queries, emit, first)
        if lists is not None:
            results = _interleave(lists)
        else:
            logger.warning("[finder] Tavily could not answer; using Anthropic's web search instead")
            first_line = first + len(queries)
    if results is None:
        results = await _anthropic_search(queries, lane=lane, today=today, emit=emit, first=first_line)
        if results is None:
            return None

    kept: list[dict] = []
    seen: set[str] = set()
    for r in results:
        checked = pages.checked_url(r.get("url"))
        if checked is None or _blocked(checked[0]):
            continue
        canonical = rules.canonical_url(checked[0])
        if canonical in known:
            already.add(canonical)
            continue
        if canonical in seen or canonical in skip:
            continue
        seen.add(canonical)
        kept.append({"title": r.get("title") or "", "url": checked[0], "canonical": canonical,
                     "aggregator": rules.is_aggregator(checked[0])})
        if len(kept) == RESULTS_KEPT:
            break
    return kept


# ── Reading the pages ────────────────────────────────────────────────────────

def _reading_order(results: list[dict]) -> list[dict]:
    """Each opportunity's own pages before list sites (only an own page can
    give a verified listing), at most PAGES_PER_SITE from one site."""
    ordered = [r for r in results if not r["aggregator"]] + [r for r in results if r["aggregator"]]
    out: list[dict] = []
    per_site: dict[str, int] = {}
    for r in ordered:
        site = pages.site_of(r["url"])
        if per_site.get(site, 0) >= PAGES_PER_SITE:
            continue
        per_site[site] = per_site.get(site, 0) + 1
        out.append(r)
    return out


async def _read(results: list[dict], *, known: set[str], already: set[str],
                emit: Optional[Emit], line: str = "read", first_shot: int = 1) -> list[pages.Page]:
    queue = _reading_order(results)
    if not queue:
        return []
    await progress_line(emit, line, f"Reading {_plural(min(len(queue), PAGES_READ), 'page')}", "active")
    gate = asyncio.Semaphore(FETCH_AT_ONCE)

    shots = iter(range(first_shot, first_shot + MAX_FETCHES))

    async def fetch(r: dict) -> Optional[pages.Page]:
        async with gate:
            shot = f"page-{next(shots)}"
            await screen.page(emit, shot, r["url"], title=r.get("title") or "")
            page = _usable(await pages.fetch_page(r["url"]))
            if page is None:
                await screen.page(emit, shot, r["url"], title=r.get("title") or "", status="failed")
            else:
                await screen.page(emit, shot, page.final_url, title=page.title or r.get("title") or "",
                                  text=page.text, status="done")
            return page

    read: list[pages.Page] = []
    seen: set[str] = set()
    tried = 0
    while queue and len(read) < PAGES_READ and tried < MAX_FETCHES:
        wave = queue[:min(PAGES_READ - len(read), MAX_FETCHES - tried)]
        queue = queue[len(wave):]
        tried += len(wave)
        for page in await asyncio.gather(*[fetch(r) for r in wave]):
            if page is None:
                continue
            canonical = rules.canonical_url(page.final_url)
            if canonical in known:              # it redirected to something already on the board
                already.add(canonical)
                continue
            if canonical in seen or len(read) == PAGES_READ:
                continue
            seen.add(canonical)
            read.append(page)
    if read:
        await progress_line(emit, line, f"Read {_plural(len(read), 'page')}", "done")
    else:
        await progress_line(emit, line, "Couldn't open any of those pages", "failed")
    return read


# ── Why it fits ──────────────────────────────────────────────────────────────

async def _explain(listings: list[dict], *, brief: dict, record_text: str, record_items: list) -> None:
    """Sets fit_reason and record_ref on each listing. A reason stays only when
    it names an item of the student's record (record_ref, spelled as the
    record spells it) and says nothing about chances; every other listing gets
    the plain line built here."""
    want = clean_text(brief.get("want"), FALLBACK_WANT_CHARS)
    fallback = clean_text(f"Matches what you asked for: {want}", FIT_CHARS) if want else "Matches what you asked for."
    for listing in listings:
        listing["fit_reason"], listing["record_ref"] = fallback, ""
    items: dict[str, str] = {}
    for value in record_items or []:
        name = clean_text(value, 160)
        if name:
            items.setdefault(rules.plain(name), name)
    if not listings or not items:
        return
    try:
        raw = await tool_completion(
            model=FINDER_FIT_MODEL, tool=prompts.FIT_TOOL, max_tokens=2700, label="finder_fit",
            prompt=prompts.fit_prompt(brief=brief, record_text=research_record(record_text),
                                      record_items=list(items.values())[:MAX_RECORD_ITEMS], listings=listings))
    except ModelUnavailable as exc:
        logger.warning(f"[finder_fit] {FINDER_FIT_MODEL} unavailable: {type(exc).__name__}")
        return
    fits = raw.get("fits") if isinstance(raw, dict) else None
    if not isinstance(fits, list):
        logger.warning("[finder_fit] no usable reply")
        return
    done: set[int] = set()
    for fit in fits:
        if not isinstance(fit, dict):
            continue
        n = fit.get("index")
        if isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= len(listings) or n in done:
            continue
        ref = items.get(rules.plain(fit.get("record_item")))
        reason = clean_text(fit.get("reason"), FIT_CHARS)
        if not ref or not reason or not rules.no_odds(reason) or rules.plain(ref) not in rules.plain(reason):
            continue
        done.add(n)
        listings[n - 1]["fit_reason"], listings[n - 1]["record_ref"] = reason, ref


# ── The nodes ────────────────────────────────────────────────────────────────

async def queries_node(state: FindState, config) -> dict:
    emit = _ctx(config).get("emit")
    looks = state.get("looks", 0) + 1
    line = _line("queries", looks)
    used = list(state.get("used_queries") or [])
    names = _student_names(state.get("record_text"))
    if looks == 1:
        await progress_line(emit, line, f"Writing {QUERY_COUNT} searches", "active")
        queries = await _write_queries(state["brief"], state["today"], names)
        await progress_line(emit, line, f"Wrote {len(queries)} {'search' if len(queries) == 1 else 'searches'}",
                            "done")
    else:
        await progress_line(emit, line, f"Nothing usable yet, so writing {QUERY_COUNT} new searches", "active")
        queries = await _write_queries(state["brief"], state["today"], names,
                                       reason=state.get("retry_note") or "", tried=used)
        if queries:
            await progress_line(emit, line,
                                f"Wrote {len(queries)} new {'search' if len(queries) == 1 else 'searches'}", "done")
        else:
            await progress_line(emit, line, "No new searches left to try", "failed")
    return {"looks": looks, "queries": queries, "used_queries": used + queries}


def after_queries(state: FindState, config) -> str:
    # A first look always searches, as it always did; a later one with nothing
    # new to search ends with what the first found.
    return "search" if state.get("queries") or state.get("looks", 1) <= 1 else "fit"


async def search_node(state: FindState, config) -> dict:
    emit = _ctx(config).get("emit")
    looks = state["looks"]
    queries = state.get("queries") or []
    already = set(state.get("already") or ())
    results = await _search(queries, lane=state["lane"], today=state["today"], known=state["known"],
                            already=already, emit=emit, first=1 + (looks - 1) * SEARCH_LINES_PER_LOOK,
                            skip=frozenset(state.get("looked_at") or ()))
    searches = state.get("searches", 0) + len(queries)
    if results is None:
        logger.warning(f"[finder] {state['lane']} find: no search could run (look {looks})")
        # None for the caller only when no look ever searched; a later look
        # that fails ends with what the first found.
        return {"results": None, "already": already, "searches": searches, "failed": looks <= 1,
                "retry_note": ""}
    looked_at = set(state.get("looked_at") or ()) | {r["canonical"] for r in results}
    return {"results": results, "already": already, "searches": searches, "looked_at": looked_at,
            "results_seen": state.get("results_seen", 0) + len(results)}


def after_search(state: FindState, config) -> str:
    if state.get("results") is None:
        return END if state.get("failed") else "fit"
    return "read"


async def read_node(state: FindState, config) -> dict:
    emit = _ctx(config).get("emit")
    looks = state["looks"]
    already = set(state.get("already") or ())
    results = state.get("results") or []
    read = await _read(results, known=state["known"], already=already, emit=emit,
                       line=_line("read", looks), first_shot=1 + (looks - 1) * MAX_FETCHES)
    out = {"read": read, "already": already, "pages_read": state.get("pages_read", 0) + len(read)}
    if not read:
        logger.info(f"[finder] {state['lane']} find: {len(results)} results, no page opened, "
                    f"{len(already)} already (look {looks})")
        if not results and already:
            out["retry_note"] = "Every page the searches found is already on the student's board."
        elif not results:
            out["retry_note"] = "The searches found no pages that were new and allowed."
        else:
            out["retry_note"] = "None of the pages the searches found would open."
    return out


def _merge_dropped(before: list, new: list, kept: list) -> list:
    kept_titles = {_title_key(listing["title"]) for listing in kept}
    out: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for drop in list(before or []) + list(new or []):
        key = (_title_key(drop["title"]), drop["reason"])
        if key[0] in kept_titles or key in seen:
            continue
        seen.add(key)
        out.append(drop)
    return out[:MAX_DROPPED]


def _nothing_usable(checked: int, dropped: list, more: set) -> str:
    """Why a look that read pages kept nothing, for the next look's prompt."""
    if not checked:
        return ("The pages that opened showed no opportunity that could be checked: they were list pages, "
                "news or general pages, not an opportunity's own page.")
    reasons: list[str] = []
    for drop in dropped:
        message = rules.DROP_MESSAGES.get(drop.get("reason"), "")
        if message and message not in reasons:
            reasons.append(message)
    if reasons:
        return clean_text("Every opportunity it found was left out. " + " ".join(reasons[:4]), REASON_CHARS)
    if more:
        return "Every opportunity it found is already on the student's board."
    return "Nothing it found could be kept."


async def check_node(state: FindState, config) -> dict:
    emit = _ctx(config).get("emit")
    looks = state["looks"]
    line = _line("check", looks)
    read = state.get("read") or []
    brief, today, lane = state["brief"], state["today"], state["lane"]
    await progress_line(emit, line, f"Checking what {_plural(len(read), 'page')} say", "active")
    pages_for_prompt = [{"url": p.final_url, "title": p.title, "text": p.text[:PAGE_PROMPT_CHARS]} for p in read]
    got = await research._ask(label="finder_extract",
                              prompt=prompts.extract_prompt(brief=brief, pages=pages_for_prompt, today=today),
                              tool=prompts.EXTRACT_TOOL, max_tokens=6000, openai_model=FINDER_EXTRACT_MODEL,
                              expect="listings")
    if got is None:
        await progress_line(emit, line, "Couldn't read those pages just now", "failed")
        logger.warning(f"[finder] {lane} find: no model could read {len(read)} pages (look {looks})")
        # As before, None on the first look; a later look ends with what the first found.
        return {"failed": looks <= 1, "kept": [], "retry_note": ""}

    kept, dropped, more, checked = await asyncio.to_thread(research._check_all, got["listings"], read, brief,
                                                           today, state["known"])
    if checked:
        await progress_line(emit, line, f"Checked {_plural(checked, 'listing')}, kept {len(kept)}", "done")
    else:
        await progress_line(emit, line, "Nothing on those pages could be checked", "failed")
    out = {"kept": kept, "dropped": _merge_dropped(state.get("dropped"), dropped, kept),
           "already": set(state.get("already") or ()) | more, "checked": state.get("checked", 0) + checked}
    if not kept:
        out["retry_note"] = _nothing_usable(checked, dropped, more)
    return out


def _look_again(state: FindState) -> bool:
    elapsed = (datetime.now(timezone.utc) - state["started"]).total_seconds()
    return (not state.get("kept") and bool(state.get("retry_note")) and state.get("looks", 1) < MAX_LOOKS
            and state.get("searches", 0) + QUERY_COUNT <= SEARCHES_PER_FIND and elapsed < LOOK_AGAIN_BEFORE)


def after_read(state: FindState, config) -> str:
    if state.get("read"):
        return "check"
    return "queries" if _look_again(state) else "fit"


def after_check(state: FindState, config) -> str:
    if state.get("failed"):
        return END
    return "queries" if _look_again(state) else "fit"


async def fit_node(state: FindState, config) -> dict:
    emit = _ctx(config).get("emit")
    kept = list(state.get("kept") or [])
    if kept:
        await progress_line(emit, "fit", "Explaining why each one fits you", "active")
        await _explain(kept, brief=state["brief"], record_text=state.get("record_text") or "",
                       record_items=state.get("record_items") or [])
        await progress_line(emit, "fit", "Explained why each one fits you", "done")

    today = state["today"]
    listings = rules.rank(kept, today)
    dropped = list(state.get("dropped") or [])
    already = state.get("already") or set()
    seconds = (datetime.now(timezone.utc) - state["started"]).total_seconds()
    logger.info(f"[finder] {state['lane']} find: {state.get('looks', 1)} look(s), {state.get('searches', 0)} searches, "
                f"{state.get('results_seen', 0)} results, {state.get('pages_read', 0)} pages read, "
                f"{state.get('checked', 0)} checked, {len(kept)} kept, {len(listings)} shown, {len(dropped)} dropped, "
                f"{len(already)} already, {seconds:.1f}s")
    return {"result": {"listings": listings, "dropped": dropped, "already": len(already)}}


def _build_find_graph():
    g = StateGraph(FindState)
    g.add_node("queries", queries_node)
    g.add_node("search", search_node)
    g.add_node("read", read_node)
    g.add_node("check", check_node)
    g.add_node("fit", fit_node)
    g.add_edge(START, "queries")
    g.add_conditional_edges("queries", after_queries, ["search", "fit"])
    g.add_conditional_edges("search", after_search, ["read", "fit", END])
    g.add_conditional_edges("read", after_read, ["check", "queries", "fit"])
    g.add_conditional_edges("check", after_check, ["queries", "fit", END])
    g.add_edge("fit", END)
    return g.compile()


FIND_GRAPH = _build_find_graph()


async def run_find(*, brief: dict, lane: str, record_text: str, record_items: list, known: set, today: date,
                   emit: Optional[Emit]) -> Optional[dict]:
    """One find through the graph: research.find_listings's result, or None
    when no search could run or no model could read what the first look found."""
    state: FindState = {
        "brief": brief, "lane": lane, "record_text": record_text, "record_items": list(record_items or []),
        "known": known, "today": today, "started": datetime.now(timezone.utc),
        "looks": 0, "searches": 0, "used_queries": [], "looked_at": set(), "results_seen": 0, "pages_read": 0,
        "checked": 0, "kept": [], "dropped": [], "already": set(), "retry_note": "", "failed": False,
    }
    out = await FIND_GRAPH.ainvoke(state, config={"configurable": {"talon": {"emit": emit}}})
    if out.get("failed"):
        return None
    return out.get("result")
