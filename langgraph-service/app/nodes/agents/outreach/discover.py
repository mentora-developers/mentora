"""
Beaker v2's discovery: one goal becomes 10 to 15 real people or organizations
the student can pick from. A fixed pipeline (Talon's shape, finder/graph.py),
not a model deciding what to do:

- plan: Haiku writes DISCOVERY_QUERIES short web searches; code writes them
  from the goal when the model cannot.
- search-1..n: Tavily runs them at once (search_pool, each search recorded in
  the cost ledger there). With no key, or when no key can answer, Anthropic's
  web search tool searches instead (about ten times dearer).
- pick: Haiku reads the results (titles, links and snippets, fenced as data)
  in one call and names the candidates by result number, and
  clean_candidates_v2 checks every one in code.

No pages are fetched here: a candidate's pages are read only once the student
ticks them (facts.py). No database either.

The rules in code (clean_candidates_v2): the link must be one the searches
returned (research.usable_url: https, not a blocked site), and a public URL
pages.py could fetch; nobody who looks like a school student
(research.looks_like_a_school_student); one entry per name, and one per
organization's domain for an organization; nobody already on the student's
board; org_domain is the source link's own domain, never the model's word.

The student's name never reaches a model or a search: the record goes through
names.research_record, the goal through names.without_name, and every search
loses the full name in code. Goals, searches and names are never logged; log
lines carry counts and error types.

None means no search could run, or no model could read the results: the
caller refunds. [] means it ran and nothing usable came back.
"""
import asyncio
import logging
from typing import Optional

from app import search_pool
from app.llm import ModelUnavailable, search_completion, tool_completion
from app.models import OUTREACH_FIND_MODEL
from app.nodes.agents import screen
from app.nodes.agents.finder.research import _student_names, _without_names
from app.nodes.agents.names import research_record, without_name
from app.nodes.agents.outreach import pages, prompts
from app.nodes.agents.outreach.research import (
    OUTREACH_BLOCKED, Emit, _found_label, _name_key, _SearchLines, looks_like_a_school_student, progress_line,
    usable_url,
)
from app.nodes.agents.outreach.voices import PURPOSES
from app.nodes.common import clean_text

logger = logging.getLogger(__name__)

FIND_MIN = 10                   # candidates the model is asked for, at least
FIND_MAX = 15                   # and at most; the most a find shows
FIND_KEEP_MIN = 3               # fewer usable than this and the service refunds the find
DISCOVERY_QUERIES = 4
GOAL_MAX = 300                  # one limit everywhere, chat's hand-off included
FIND_DEADLINE = 60.0            # seconds the service gives a whole find

QUERY_CHARS = 120
QUERY_MIN_WORDS = 2
QUERY_MAX_WORDS = 12
RESULTS_SHOWN = 40              # results the candidate reader sees, every search's best first
FALLBACK_SEARCHES = 3
RAW_MAX = 30                    # model entries looked at
REASON_CHARS = 140
WHY_CHARS = 300

DEFAULT_PURPOSE = "informational"
DEFAULT_REASONS = {
    "person": "A named person is more likely to read it and write back.",
    "inbox": "A shared inbox reaches whoever handles questions like yours.",
}


# ── The searches ─────────────────────────────────────────────────────────────

def _clean_query(value, names: list[str]) -> str:
    text = _without_names(clean_text(value, 400), names)
    text = text.replace('"', " ").replace("“", " ").replace("”", " ")
    return clean_text(" ".join(text.split()[:QUERY_MAX_WORDS]), QUERY_CHARS)


def _fallback_queries(goal: str) -> list[str]:
    """The goal itself, then two plain angles on it, for when the model gives
    fewer searches than it should."""
    base = " ".join(goal.split()[:QUERY_MAX_WORDS - 1])
    return [goal, f"{base} faculty", f"{base} team"]


def _names(record_text: str, names) -> list[str]:
    """The student's name: the ones the caller gave (the profile's), and the
    record's "Name:" line when it still has one."""
    given = [n.strip() for n in (names or []) if isinstance(n, str) and n.strip()]
    return list(dict.fromkeys(given + _student_names(record_text)))


async def write_queries(goal: str, *, record_text: str, names=None) -> list[str]:
    """DISCOVERY_QUERIES short web searches for the goal, never carrying the
    student's name. Code-built ones fill in for any the model did not give,
    so this never fails."""
    names = _names(record_text, names)
    goal = _private(clean_text(goal, GOAL_MAX), names)
    try:
        raw = await tool_completion(
            model=OUTREACH_FIND_MODEL, tool=prompts.DISCOVER_QUERIES_TOOL, max_tokens=600, label="outreach_queries",
            prompt=prompts.discover_queries_prompt(goal=goal, record_text=research_record(record_text),
                                                   count=DISCOVERY_QUERIES))
    except ModelUnavailable as exc:
        logger.warning(f"[outreach_queries] model unavailable: {type(exc).__name__}")
        raw = None
    got = raw.get("queries") if isinstance(raw, dict) and isinstance(raw.get("queries"), list) else []
    queries: list[str] = []
    for value in list(got) + _fallback_queries(goal):
        query = _clean_query(value, names)
        if len(query.split()) >= QUERY_MIN_WORDS and query.lower() not in {q.lower() for q in queries}:
            queries.append(query)
        if len(queries) == DISCOVERY_QUERIES:
            break
    return queries


def _private(text: str, names: list[str]) -> str:
    """text without the student's name (the whole of it, or a part standing
    as a name: "I'm Ada" too), for a prompt, a search or a progress line."""
    for full in names:
        text = without_name(text, full)
    return text

async def _tavily(queries: list[str], emit: Optional[Emit]) -> Optional[list[list[dict]]]:
    """Each query's results, run at once. None when not one search went
    through, so the caller can fall back."""
    async def one(n: int, query: str) -> Optional[list[dict]]:
        line = f"search-{n}"
        await progress_line(emit, line, f"Searching: {clean_text(query, 55)}", "active")
        await screen.search(emit, line, query)
        try:
            found = await search_pool.tavily.web_search(query, blocked=OUTREACH_BLOCKED)
        except search_pool.SearchUnavailable:
            await progress_line(emit, line, "That search did not go through", "failed")
            await screen.search(emit, line, query, [], status="failed")
            return None
        await progress_line(emit, line, _found_label(len(found), _domains(found)), "done")
        await screen.search(emit, line, query, found, status="done")
        return found

    got = await asyncio.gather(*[one(n, q) for n, q in enumerate(queries, start=1)])
    if all(g is None for g in got):
        return None
    return [g for g in got if g is not None]


def _domains(results: list[dict]) -> list[str]:
    out: list[str] = []
    for r in results:
        host = pages.domain_of(r.get("url"))
        if host and host not in out:
            out.append(host)
    return out[:3]


async def _anthropic_search(goal: str, queries: list[str], emit: Optional[Emit],
                            first: int) -> Optional[list[dict]]:
    """Results from Anthropic's web search tool, kept only when a search
    really returned them, titles only (a snippet the model wrote is not one
    the search returned). None when it could not search."""
    lines = _SearchLines(emit, first=first)
    await lines.start()
    try:
        raw, found, stats = await search_completion(
            model=OUTREACH_FIND_MODEL, prompt=prompts.discover_search_prompt(goal=goal, queries=queries),
            submit_tool=prompts.DISCOVER_SEARCH_TOOL, max_tokens=4000, label="outreach_search",
            max_searches=FALLBACK_SEARCHES, blocked_domains=OUTREACH_BLOCKED, on_event=lines.on_event)
    except ModelUnavailable as exc:
        logger.warning(f"[outreach_search] Anthropic's web search is unavailable: {type(exc).__name__}")
        await lines.finish()
        return None
    await lines.finish()
    # "Nothing found" is honest only when a search ran and came back.
    if not found and not (stats.get("searches", 0) > 0 and stats.get("errors", 0) == 0):
        logger.warning(f"[outreach_search] no search ran cleanly: {stats}")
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


async def _search(goal: str, queries: list[str], emit: Optional[Emit]) -> Optional[list[dict]]:
    """Up to RESULTS_SHOWN distinct, fetchable, unblocked results, every
    search's first result before any search's second. None when no search
    could run."""
    results: Optional[list[dict]] = None
    first_line = 1
    if search_pool.tavily.configured():
        lists = await _tavily(queries, emit)
        if lists is not None:
            results = [x[i] for i in range(max((len(x) for x in lists), default=0)) for x in lists if i < len(x)]
        else:
            logger.warning("[outreach_search] Tavily could not answer; using Anthropic's web search instead")
            first_line = len(queries) + 1
    if results is None:
        results = await _anthropic_search(goal, queries, emit, first_line)
        if results is None:
            return None

    kept: list[dict] = []
    seen: set[str] = set()
    allowed = {r.get("url") for r in results if isinstance(r, dict)}
    for r in results:
        url = usable_url(r.get("url"), allowed) if isinstance(r, dict) else None
        if not url or url in seen or pages.checked_url(url) is None:
            continue
        seen.add(url)
        kept.append({"title": clean_text(r.get("title"), 160), "url": url,
                     "snippet": clean_text(r.get("snippet"), 400)})
        if len(kept) == RESULTS_SHOWN:
            break
    return kept


# ── The candidates ───────────────────────────────────────────────────────────

def _exclude_keys(exclude) -> set[str]:
    """Name keys of everyone on the student's board. The service may pass
    names or keys already made by research._name_key; a key is its own key."""
    names = (exclude or {}).get("names") if isinstance(exclude, dict) else None
    out: set[str] = set()
    for value in names or ():
        key = _name_key(value) if isinstance(value, str) else ""
        if key:
            out.add(key)
    return out


def clean_candidates_v2(raw, allowed: set[str], *, exclude: dict, limit: int) -> list[dict]:
    """The model's candidates that hold up, numbered from 0 (the stored and
    shown shape, spec 3.1). Each one's link is a search result's
    (research.usable_url) that pages.py could fetch, and its org_domain is
    that link's own domain. Nobody who looks like a school student, nobody on
    the board (exclude["names"]), one entry per name and one organization per
    domain. Every text field is cleaned and clipped. exclude["emails"] is the
    service's to use at send time: a candidate has no address yet."""
    excluded = _exclude_keys(exclude)
    out: list[dict] = []
    names: set[str] = set()
    orgs: set[str] = set()
    for item in (raw if isinstance(raw, list) else [])[:RAW_MAX]:
        if not isinstance(item, dict):
            continue
        name = clean_text(item.get("name"), 120)
        key = _name_key(name)
        title = clean_text(item.get("title"), 160)
        organization = clean_text(item.get("organization"), 160)
        kind = item.get("kind") if item.get("kind") in ("person", "org") else ("person" if key else "org")
        url = usable_url(item.get("source_url"), allowed)
        if not url or pages.checked_url(url) is None:
            continue
        org_domain = pages.site_of(url)
        if not org_domain or looks_like_a_school_student(title, organization):
            continue
        if kind == "person":
            if not key or key in names or key in excluded:
                continue
        else:
            if not organization or org_domain in orgs:
                continue
            orgs.add(org_domain)            # an organization on the board keeps its domain's twins out too
            if _name_key(organization) in excluded or (key and (key in names or key in excluded)):
                continue
        if key:
            names.add(key)
        if kind == "person":
            suggest, reason = "person", ""
        else:
            suggest = item.get("suggest") if item.get("suggest") in ("person", "inbox") else "person"
            reason = clean_text(item.get("suggest_reason"), REASON_CHARS) or DEFAULT_REASONS[suggest]
        hint = item.get("purpose_hint") if item.get("purpose_hint") in PURPOSES else DEFAULT_PURPOSE
        out.append({
            "index": len(out),
            "kind": kind,
            "name": name,
            "title": title,
            "organization": organization,
            "org_domain": org_domain,
            "why": clean_text(item.get("why"), WHY_CHARS),
            "source_url": url,
            "source_title": clean_text(item.get("source_title"), 160) or pages.domain_of(url),
            "suggest": suggest,
            "suggest_reason": reason,
            "purpose_hint": hint,
        })
        if len(out) == limit:
            break
    return out


def _with_sources(raw: list, results: list[dict]) -> list:
    """The model names each candidate by result number; the link and title
    are taken from that result here, so a link is never the model's own."""
    out = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        n = item.get("result")
        if isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= len(results):
            item = {**item, "source_url": results[n - 1]["url"], "source_title": results[n - 1]["title"]}
        else:
            item = {k: v for k, v in item.items() if k not in ("source_url", "source_title")}
        out.append(item)
    return out


async def discover(goal: str, *, record_text: str, exclude: dict, emit, names=None) -> Optional[list[dict]]:
    """Up to FIND_MAX candidates for a goal (clean_candidates_v2's shape).
    None when no search could run or no model could read the results (the
    caller refunds); [] when it ran and nothing usable came back.

    exclude = {"names": the name keys (or names) on the student's board,
    "emails": recipient keys already sent to}.

    names: the student's name (the service gives the profile's, since the
    record it passes has lost its "Name:" line; a record that still has one
    adds it). The goal is where the name can hide (a student, or the chat
    advisor, writing "I'm Ada Chen..."), so it is taken out first, whole or
    a part standing as a name, before any query, prompt, search or progress
    line is made from the goal."""
    names = _names(record_text, names)
    goal = _private(clean_text(goal, GOAL_MAX), names)
    await progress_line(emit, "plan", "Planning the searches", "active")
    queries = await write_queries(goal, record_text=record_text, names=names)
    await progress_line(emit, "plan", f"Planned {len(queries)} searches", "done")

    results = await _search(goal, queries, emit)
    if results is None:
        await progress_line(emit, "pick", "The searches did not go through", "failed")
        return None
    if not results:
        await progress_line(emit, "pick", "The searches found no pages", "failed")
        return []

    await progress_line(emit, "pick", f"Reading {len(results)} results for people to write to", "active")
    try:
        raw = await tool_completion(
            model=OUTREACH_FIND_MODEL, tool=prompts.CANDIDATES_TOOL, max_tokens=5000, label="outreach_candidates",
            prompt=prompts.candidates_prompt(goal=goal, record_text=research_record(record_text),
                                             results=results, low=FIND_MIN, high=FIND_MAX))
    except ModelUnavailable as exc:
        logger.warning(f"[outreach_candidates] model unavailable: {type(exc).__name__}")
        raw = None
    if not isinstance(raw, dict) or not isinstance(raw.get("candidates"), list):
        logger.warning("[outreach_candidates] no usable reply")
        await progress_line(emit, "pick", "Beaker could not read the results", "failed")
        return None

    allowed = {r["url"] for r in results}
    found = clean_candidates_v2(_with_sources(raw["candidates"], results), allowed, exclude=exclude, limit=FIND_MAX)
    logger.info(f"[outreach_candidates] {len(raw['candidates'])} proposed, {len(found)} kept")
    if found:
        await progress_line(emit, "pick", f"Found {len(found)} people and organizations", "done")
    else:
        await progress_line(emit, "pick", "Nobody on those pages was a good fit", "failed")
    return found
