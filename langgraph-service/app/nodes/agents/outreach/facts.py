"""
Beaker v2: one picked candidate's pages, the facts on them, and an address.

For each person or organization the student ticked (discover.py found them),
research_candidate:
1. Fetches the candidate's source page (a page a search returned) and, at the
   same time, runs at most CANDIDATE_SEARCHES extra Tavily search (their name
   and organization plus "email", or the organization plus "contact"). Up to
   PAGES_PER_CANDIDATE - 1 of its results on the candidate's own site are
   fetched too, all at once. Every fetch goes through pages.fetch_page, with
   all its guards, by way of research._fetch_cached (a redirect to a blocked
   site counts as not fetched), and a page that left the candidate's site is
   not read.
2. Haiku reads the page texts (fenced as data) once and reports the person,
   for an organization the best named contact, facts with the page each came
   from, and the addresses it saw.
3. Code checks all of it with research.py's own rules: a fact stays only on a
   page Beaker read, borne out by that page's text (supported_facts) and with
   its exact link (usable_url); a named person must be the candidate
   (same_person) and named on a page read; a school student is refused
   (looks_like_a_school_student, or the model's own read); a person's address
   goes through research._verified_email unchanged; a team inbox through
   inbox_address below.

The address the student asked for comes first (choice "person" or "inbox");
when there is none, the other kind is tried, and address_kind says which was
found. With neither, verified_email is None and the student can paste one.

Never raises: anything that goes wrong is {"status": "not_found", "message"}
for the student, and the caller refunds that draft. No database, and nothing
is logged but counts and error types.
"""
import asyncio
import logging
import re
from typing import Awaitable, Callable, Optional
from urllib.parse import urlsplit

from app import search_pool
from app.llm import ModelUnavailable, tool_completion
from app.models import OUTREACH_FACTS_MODEL
from app.nodes.agents.finder.rules import AGGREGATOR_SITES
from app.nodes.agents.outreach import pages, prompts
from app.nodes.agents.outreach.research import (
    _HONORIFICS, LABEL_CHARS, MAX_FACTS, OUTREACH_BLOCKED, REFUSE_MINOR, REFUSE_PRIVATE, SOURCE_SEARCH, SUPPORT_TEXT_MIN,
    _blocked, _clean_facts, _fetch_cached, _sources, _stayed, _verified_email, _words_on, is_role_address,
    looks_like_a_school_student, name_matches_address, name_tokens, refusal, same_person, supported_facts,
    usable_url,
)
from app.nodes.common import clean_text

logger = logging.getLogger(__name__)

PAGES_PER_CANDIDATE = 3
CANDIDATE_SEARCHES = 1          # at most one extra search per candidate (it is the only search here)
PAGE_PROMPT_CHARS = 6000        # of each page, in the prompt
SEARCH_RESULTS_CONSIDERED = 10
MAX_PROPOSALS = 6               # addresses tried through _verified_email

EmitLine = Callable[[str, str], Awaitable[None]]

NO_PAGE = "Beaker could not open their page just now."
NO_FACTS = "Beaker could not find enough on their pages to write an email with sources."
SOMEONE_ELSE = "The pages Beaker found seem to be about someone else, so it stopped here."
UNREADABLE = "Beaker could not read their pages just now. Please try again in a minute."

# Shared inboxes worth a student's email, most fitting first: a general one,
# then one for jobs and internships, then a team's or a program's. A mailbox
# that is a machine's or an office's back room (noreply@, abuse@, billing@)
# never is.
_INBOX_ORDER = (
    ("contact", "contacts", "info", "information", "hello", "hi", "inquiries", "enquiries", "inquiry", "general",
     "questions", "ask"),
    ("careers", "jobs", "hiring", "recruiting", "internships", "internship", "join"),
    ("team", "office", "lab", "labs", "outreach", "program", "programs", "education", "volunteer", "volunteers",
     "community", "admissions", "admission", "students"),
)
_NOT_AN_INBOX = frozenset({
    "noreply", "donotreply", "no", "reply", "webmaster", "postmaster", "hostmaster", "abuse", "privacy",
    "security", "billing", "accounts", "accounting", "orders", "unsubscribe", "dmarc", "bounce", "bounces",
    "mailer", "daemon", "legal", "dpo", "gdpr", "invoices", "payments",
    # Offices that answer someone else: the press, sales, fundraising, staff
    # and IT desks. A student's question is not theirs to route.
    "press", "media", "news", "pr", "communications", "comms", "sales", "marketing", "hr", "giving", "donate",
    "donations", "development", "advancement", "alumni", "registrar", "help", "helpdesk", "support", "admin",
    "administrator", "it",
})
# A university's admissions or student office is an organization's inbox only
# when the student picked the organization; it is never a person's.
_NOT_A_PERSONS_INBOX = frozenset({"admissions", "admission", "students", "student"})
# Sites that write about other people and organizations: their inboxes are
# the site's own, never the recipient's. Not exhaustive: an inbox must also be
# on a site the candidate plausibly owns (owns_site).
_OTHERS_SITES = AGGREGATOR_SITES | frozenset({
    "linkedin.com", "facebook.com", "instagram.com", "x.com", "twitter.com", "tiktok.com", "youtube.com",
    "wikipedia.org", "medium.com", "substack.com", "yelp.com", "crunchbase.com", "guidestar.org", "candid.org",
    "charitynavigator.org", "eventbrite.com", "meetup.com", "patch.com", "nytimes.com", "washingtonpost.com",
    "wsj.com", "usatoday.com", "latimes.com", "cnn.com", "foxnews.com", "nbcnews.com", "cbsnews.com", "npr.org",
    "apnews.com", "reuters.com", "bloomberg.com", "forbes.com", "businessinsider.com", "huffpost.com",
    "theguardian.com", "bbc.com", "bbc.co.uk", "yahoo.com", "msn.com", "prnewswire.com", "businesswire.com",
    "globenewswire.com", "eurekalert.org", "phys.org", "sciencedaily.com", "tampabay.com",
})
# Domains that belong to an institution by their suffix alone.
_INSTITUTION_SUFFIXES = ("edu", "gov", "mil")
_NAME_FILLER = frozenset({"the", "of", "and", "for", "at", "in", "on", "a", "an", "inc", "llc", "co", "ltd"})
# Only if service.py's list cannot be read: never accept these as an inbox.
_FREE_MAIL_FLOOR = frozenset({"gmail.com", "googlemail.com", "yahoo.com", "outlook.com", "hotmail.com", "live.com",
                              "aol.com", "icloud.com", "me.com", "proton.me", "protonmail.com"})


def _not_found(message: str) -> dict:
    return {"status": "not_found", "message": message}


async def _say(emit_line: Optional[EmitLine], label: str, status: str) -> None:
    """One update of this candidate's checklist line. A broken stream (or a
    caller's callable of another shape) never stops the work."""
    if emit_line is None:
        return
    try:
        await emit_line(clean_text(label, LABEL_CHARS), status)
    except Exception as exc:
        logger.warning(f"[outreach_facts] progress line failed: {type(exc).__name__}")


# ── The team inbox rule ──────────────────────────────────────────────────────

def _free_mail(address: str) -> bool:
    try:
        from app.nodes.agents.outreach.service import _free_mail as free   # service imports this module
    except Exception:                                                     # pragma: no cover
        return pages.domain_of(address) in _FREE_MAIL_FLOOR
    return free(address)


def _on_domain(address: str, org_domain: str) -> bool:
    domain = pages.domain_of(address)
    return bool(org_domain) and (domain == org_domain or domain.endswith("." + org_domain))


def _inbox_rank(address: str, *, for_person: bool = False) -> Optional[int]:
    """Where a role address stands in _INBOX_ORDER (lower is better), or None
    for one no student should write to (for_person: or one that is never a
    person's way in, such as admissions@)."""
    local = address.split("@", 1)[0].lower()
    parts = [p for p in re.split(r"[^a-z]+", local) if p]
    if not parts or any(p in _NOT_AN_INBOX for p in parts) or "".join(parts) in _NOT_AN_INBOX:
        return None
    if for_person and (any(p in _NOT_A_PERSONS_INBOX for p in parts) or "".join(parts) in _NOT_A_PERSONS_INBOX):
        return None
    for rank, words in enumerate(_INBOX_ORDER):
        if any(p in words for p in parts):
            return rank
    return len(_INBOX_ORDER)


def _significant_words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if w not in _NAME_FILLER]


def owns_site(org_domain: str, candidate: dict) -> bool:
    """Whether the site a candidate was found on is plausibly the candidate's
    own, so an inbox on it reaches them: an institution's (.edu, .gov, .mil),
    or one whose name shares a word, or a run of initials, with the
    candidate's organization or name (harborlab.org for Harbor Lab, usf.edu
    for the University of South Florida, mote.org for Mote Marine
    Laboratory). Never a site that writes about others (a news site, a
    directory, an aggregator): its inbox is its own. A source page there can
    still be read for facts; it just has no inbox for the candidate."""
    org_domain = (org_domain or "").lower()
    if not org_domain or org_domain in _OTHERS_SITES or any(org_domain.endswith("." + s) for s in _OTHERS_SITES):
        return False
    labels = org_domain.split(".")
    if labels[-1] in _INSTITUTION_SUFFIXES or (len(labels) >= 3 and labels[-2] in _INSTITUTION_SUFFIXES):
        return True
    label = labels[0]
    for text in (candidate.get("organization"), candidate.get("name")):
        words = [w for w in _significant_words(text) if w not in _HONORIFICS]
        if any(len(w) >= 4 and w in label for w in words):
            return True
        initials = "".join(w[0] for w in words if w)
        if len(initials) >= 3 and any(initials[i:i + 3] in label for i in range(len(initials) - 2)):
            return True
        if 2 <= len(initials) < 3 and label == initials:
            return True
    return False


def _institution(org_domain: str) -> bool:
    labels = (org_domain or "").split(".")
    return labels[-1] in _INSTITUTION_SUFFIXES or (len(labels) >= 3 and labels[-2] in _INSTITUTION_SUFFIXES)


def _first_part(url: str) -> str:
    try:
        path = urlsplit(url).path
    except ValueError:
        return ""
    return (path.strip("/").split("/") or [""])[0].lower()


def near_their_page(source_url: str, url: str) -> bool:
    """For a person written to through an inbox: the inbox's page is on their
    own corner of the site, not anywhere on it. The same host as their page;
    and on an institution's main host (www.usf.edu, not biology.usf.edu), the
    same first part of the path too (/marine/... for /marine/people/lee), so
    a university's admissions or press office is never "their" inbox."""
    host = pages.domain_of(source_url)
    if not host or pages.domain_of(url) != host:
        return False
    if host != pages.site_of(source_url) or not _institution(pages.site_of(source_url)):
        return True
    return bool(_first_part(source_url)) and _first_part(source_url) == _first_part(url)


def inbox_ok(address, page: Optional[pages.Page], org_domain: str, *, candidate: Optional[dict] = None) -> bool:
    """A team inbox Beaker may offer: an office's or a team's address
    (research.is_role_address), written on this fetched page, the page on the
    organization's own site before and after any redirect, the address at
    that domain or a subdomain of it, and never free mail or a machine's
    mailbox. Never a guessed one: it must be on the page.

    With the candidate (research_candidate always gives it): the site must be
    one the candidate plausibly owns (owns_site), and for a person the page
    must be near their own (near_their_page) and the inbox never an
    admissions or student office's."""
    address = pages.clean_address(address)
    if not address or page is None or not org_domain:
        return False
    if pages.site_of(page.url) != org_domain or not _stayed(page.url, page):
        return False
    for_person = isinstance(candidate, dict) and candidate.get("kind") == "person"
    if candidate is not None:
        if not owns_site(org_domain, candidate):
            return False
        if for_person and not near_their_page(candidate.get("source_url") or "", page.url):
            return False
    return (pages.page_has_email(page, address) and is_role_address(address) and _on_domain(address, org_domain)
            and not _free_mail(address) and _inbox_rank(address, for_person=for_person) is not None)


def inbox_address(page: Optional[pages.Page], org_domain: str, *, candidate: Optional[dict] = None) -> Optional[str]:
    """The best team inbox on a fetched page of the organization's own site
    (inbox_ok), or None."""
    if page is None:
        return None
    usable = [a for a in page.emails if inbox_ok(a, page, org_domain, candidate=candidate)]
    return min(usable, key=lambda a: (_inbox_rank(a), a)) if usable else None


# ── The pages ────────────────────────────────────────────────────────────────

def _extra_query(candidate: dict, choice: str) -> str:
    name, org = candidate["name"], candidate["organization"]
    if candidate["kind"] == "person" and choice == "person":
        return clean_text(f"{name} {org} email", 120)
    return clean_text(f"{org or name} contact", 120)


async def _extra_results(candidate: dict, choice: str) -> list[dict]:
    """The one extra search's results on the candidate's own site, contact
    and people pages first. [] when there is no key or it failed: the source
    page alone is still worth reading."""
    if CANDIDATE_SEARCHES < 1 or not search_pool.tavily.configured():
        return []
    try:
        found = await search_pool.tavily.web_search(_extra_query(candidate, choice), blocked=OUTREACH_BLOCKED,
                                                    count=SEARCH_RESULTS_CONSIDERED)
    except search_pool.SearchUnavailable:
        return []
    allowed = {r.get("url") for r in found if isinstance(r, dict)}
    mine = []
    for r in found:
        url = usable_url(r.get("url"), allowed) if isinstance(r, dict) else None
        if url and pages.site_of(url) == candidate["org_domain"] and pages.checked_url(url) is not None:
            mine.append({"url": url, "title": clean_text(r.get("title"), 160)})
    wanted = ("contact", "people", "team", "staff", "about", "directory", "profile", "faculty", "lab", "member")
    surname = (name_tokens(candidate["name"]) or [""])[-1]

    def score(r: dict) -> int:
        text = (r["url"] + " " + r["title"]).lower()
        return -(2 * bool(surname and surname in text) + any(w in text for w in wanted))
    return sorted(mine, key=score)


def _candidate(raw) -> Optional[dict]:
    """The stored candidate, checked again: a fetchable https link off any
    blocked site, its domain worked out from the link, and a name or an
    organization to call it."""
    if not isinstance(raw, dict):
        return None
    url = raw.get("source_url").strip() if isinstance(raw.get("source_url"), str) else ""
    if not url.startswith("https://") or _blocked(url) or pages.checked_url(url) is None:
        return None
    out = {"kind": raw.get("kind") if raw.get("kind") in ("person", "org") else "person",
           "name": clean_text(raw.get("name"), 120), "title": clean_text(raw.get("title"), 160),
           "organization": clean_text(raw.get("organization"), 160), "source_url": url,
           "source_title": clean_text(raw.get("source_title"), 160), "org_domain": pages.site_of(url)}
    if out["kind"] == "person" and not name_tokens(out["name"]):
        return None
    if not out["org_domain"] or not (out["name"] or out["organization"]):
        return None
    return out


async def _read_pages(candidate: dict, choice: str, fetched: dict) -> tuple[list[tuple[str, pages.Page]], set[str]]:
    """([(the link a search returned, its page)], every link a search
    returned). Pages that left the candidate's site or have no text are not
    read."""
    source = candidate["source_url"]
    page, extra = await asyncio.gather(_fetch_cached(source, fetched), _extra_results(candidate, choice))
    searched = {source} | {r["url"] for r in extra}
    links = [r["url"] for r in extra if r["url"] != source][:PAGES_PER_CANDIDATE - 1]
    more = await asyncio.gather(*[_fetch_cached(u, fetched) for u in links]) if links else []
    read: list[tuple[str, pages.Page]] = []
    seen: set[str] = set()
    for url, got in [(source, page)] + list(zip(links, more)):
        if (got is None or not got.text or not _stayed(url, got)
                or pages.site_of(got.final_url) != candidate["org_domain"] or got.final_url in seen):
            continue
        seen.add(got.final_url)
        searched.add(got.final_url)
        read.append((url, got))
    return read, searched


# ── Who it goes to ───────────────────────────────────────────────────────────

def _named_on(name: str, read: list[tuple[str, pages.Page]]) -> Optional[str]:
    """The link of the first page read that names this person (first and last
    name, or the last name alone for a one-word name), or None."""
    tokens = name_tokens(name)
    if not tokens:
        return None
    for url, page in read:
        words = _words_on(page)
        if tokens[-1] in words and (len(tokens) == 1 or tokens[0] in words):
            return url
    return None


def _proposals(raw_emails, person_name: str, read: list[tuple[str, pages.Page]], org_domain: str) -> list[dict]:
    """Addresses to put to research._verified_email for a person: the ones the
    model cited that are not an office's, then any on a page read, at the
    organization's domain, built from their name."""
    out: list[dict] = []
    seen: set[str] = set()
    for item in raw_emails if isinstance(raw_emails, list) else []:
        if not isinstance(item, dict):
            continue
        address = pages.clean_address(item.get("address"))
        if address and not is_role_address(address) and isinstance(item.get("url"), str) and address not in seen:
            seen.add(address)
            out.append({"address": address, "url": item["url"].strip()})
    for url, page in read:
        for address in sorted(page.emails):
            if (address not in seen and name_matches_address(person_name, address)
                    and pages.site_of(address) == org_domain):
                seen.add(address)
                out.append({"address": address, "url": url})
    return out[:MAX_PROPOSALS]


def their_own_page(name: str, url: str, read: list[tuple[str, pages.Page]]) -> bool:
    """Whether the page at url is about this person (their profile, not a
    team, staff or about page that names several people): their last name is
    in its title or in its link."""
    last = (name_tokens(name) or [""])[-1]
    if not last:
        return False
    for link, page in read:
        if link == url or page.final_url == url:
            paths = " ".join(urlsplit(u).path for u in (link, page.final_url))
            return last in name_tokens(page.title) or last in re.findall(r"[a-z]+", paths.lower())
    return False


async def _person_address(raw_emails, *, name: str, profile_url: str, read, searched: set[str], fetched: dict,
                          org_domain: str, strict: bool = False) -> tuple[Optional[str], Optional[str]]:
    """(address, the link of the page it is on), through _verified_email and
    its rules unchanged, or (None, None).

    strict (an organization's named contact, or anyone whose page here is not
    their own profile): only an address built from their name. _verified_email
    also takes the one address on a page that names them in full, which on a
    team page can be a colleague's."""
    proposals = _proposals(raw_emails, name, read, org_domain)
    if strict:
        proposals = [p for p in proposals if name_matches_address(name, p["address"])]
    for proposed in proposals + [None]:
        address, source, _kind = await _verified_email(proposed, person_name=name, profile_url=profile_url,
                                                       searched=searched, given=set(), fetched=fetched, emit=None)
        if address and (not strict or name_matches_address(name, address)):
            return address, source
    return None, None


def _team_address(raw_emails, read: list[tuple[str, pages.Page]], org_domain: str,
                  candidate: dict) -> tuple[Optional[str], Optional[str]]:
    """(a team inbox, the link of the page it is on), the model's pick first
    when it passes inbox_ok (with the candidate's own checks), or (None,
    None)."""
    by_url = {}
    for url, page in read:
        by_url.setdefault(url, page)
        by_url.setdefault(page.final_url, page)
    for item in raw_emails if isinstance(raw_emails, list) else []:
        if isinstance(item, dict) and isinstance(item.get("url"), str):
            url = item["url"].strip()
            page = by_url.get(url)
            if page is not None and inbox_ok(item.get("address"), page, org_domain, candidate=candidate):
                return pages.clean_address(item.get("address")), page.url     # the link fetched, as the search gave it
    for url, page in read:
        found = inbox_address(page, org_domain, candidate=candidate)
        if found:
            return found, url
    return None, None


# ── One candidate ────────────────────────────────────────────────────────────

async def research_candidate(candidate: dict, *, choice: str, emit_line) -> dict:
    """One picked candidate's research, in research_person's "found" shape plus
    address_kind:
      {"status": "found", "person": {"name", "title", "organization",
       "profile_url"}, "facts": [{"text", "url", "title"}], "sources": [...],
       "verified_email": str | None, "email_source_url": str | None,
       "email_source_kind": "search" | None, "address_kind": "person" |
       "inbox" | None}
    or {"status": "not_found", "message"} or research.refusal(...).

    choice is "person" or "inbox". emit_line(label, status) updates this
    candidate's one checklist line. Never raises (a cancelled caller still
    cancels)."""
    try:
        return await _research(candidate, choice, emit_line)
    except Exception as exc:
        logger.warning(f"[outreach_facts] stopped: {type(exc).__name__}")
        await _say(emit_line, "Could not finish reading their pages", "failed")
        return _not_found(UNREADABLE)


async def _research(raw_candidate: dict, choice: str, emit_line) -> dict:
    candidate = _candidate(raw_candidate)
    if candidate is None:
        await _say(emit_line, "Could not open their page", "failed")
        return _not_found(NO_PAGE)
    choice = choice if choice in ("person", "inbox") else "person"
    domain = candidate["org_domain"]
    await _say(emit_line, f"Reading their pages on {pages.domain_of(candidate['source_url'])}", "active")

    fetched: dict = {}
    read, searched = await _read_pages(candidate, choice, fetched)
    if not read:
        await _say(emit_line, "Could not open their page", "failed")
        return _not_found(NO_PAGE)

    await _say(emit_line, f"Checking {len(read)} page{'s' if len(read) != 1 else ''} for facts", "active")
    page_view = [{"url": url, "title": page.title, "text": page.text[:PAGE_PROMPT_CHARS], "emails": page.emails}
                 for url, page in read]
    try:
        raw = await tool_completion(model=OUTREACH_FACTS_MODEL, tool=prompts.FACTS_TOOL, max_tokens=3000,
                                    label="outreach_facts",
                                    prompt=prompts.facts_prompt(candidate=candidate, choice=choice, pages=page_view))
    except ModelUnavailable as exc:
        logger.warning(f"[outreach_facts] model unavailable: {type(exc).__name__}")
        raw = None
    if not isinstance(raw, dict):
        await _say(emit_line, "Could not read their pages", "failed")
        return _not_found(UNREADABLE)

    if raw.get("recipient_kind") in ("minor", "private"):
        await _say(emit_line, "Beaker only writes to adults in a professional role", "failed")
        return refusal(REFUSE_MINOR if raw.get("recipient_kind") == "minor" else REFUSE_PRIVATE)

    # Facts: only on a page read here, with enough text to check, and borne out by it.
    texts: dict[str, str] = {}
    titles: dict[str, str] = {}
    for url, page in read:
        for link in (url, page.final_url):
            texts.setdefault(link, page.text)
            titles.setdefault(link, clean_text(page.title, 160) or pages.domain_of(link))
    citable = {u for u, t in texts.items() if len(t) >= SUPPORT_TEXT_MIN}
    person_raw = raw.get("person") if isinstance(raw.get("person"), dict) else {}
    own_names = (candidate["name"], candidate["organization"], str(person_raw.get("name") or ""),
                 str(person_raw.get("organization") or ""))
    facts = _clean_facts(supported_facts(raw.get("facts"), texts, names=own_names), citable, {})
    for fact in facts:
        fact["title"] = titles.get(fact["url"]) or pages.domain_of(fact["url"])
    facts = facts[:MAX_FACTS]
    if not facts:
        await _say(emit_line, "Not enough on their pages to cite", "failed")
        return _not_found(NO_FACTS)

    contact_raw = raw.get("named_contact") if isinstance(raw.get("named_contact"), dict) else {}
    organization = clean_text(person_raw.get("organization"), 160) or candidate["organization"]

    # Who: the candidate themself, or an organization's named contact, never
    # anyone a page read here does not name.
    named: Optional[dict] = None
    if candidate["kind"] == "person":
        found_name = clean_text(person_raw.get("name"), 120) or candidate["name"]
        where = _named_on(found_name, read)
        if not same_person(candidate["name"], found_name) or not where:
            await _say(emit_line, "Their pages seem to be about someone else", "failed")
            return _not_found(SOMEONE_ELSE)
        named = {"name": found_name, "title": clean_text(person_raw.get("title"), 160) or candidate["title"],
                 "where": where}
    else:
        for name, title in ((candidate["name"], candidate["title"]),
                            (clean_text(contact_raw.get("name"), 120), clean_text(contact_raw.get("title"), 160))):
            where = _named_on(name, read) if name else None
            if where and not looks_like_a_school_student(title, organization):
                named = {"name": name, "title": title, "where": where}
                break
    if named and looks_like_a_school_student(named["title"], organization):
        await _say(emit_line, "Beaker only writes to adults in a professional role", "failed")
        return refusal(REFUSE_MINOR)

    # The address: the kind the student asked for first, then the other.
    email = source = kind = None
    order = ("person", "inbox") if choice == "person" else ("inbox", "person")
    for wanted in order:
        if wanted == "person" and named:
            strict = candidate["kind"] == "org" or not their_own_page(named["name"], named["where"], read)
            email, source = await _person_address(raw.get("emails"), name=named["name"], profile_url=named["where"],
                                                  read=read, searched=searched, fetched=fetched, org_domain=domain,
                                                  strict=strict)
        elif wanted == "inbox":
            email, source = _team_address(raw.get("emails"), read, domain, candidate)
        if email:
            kind = wanted
            break

    # Writing to a person, unless the student chose the team (or the
    # organization names nobody) and the address is not a person's own.
    if named and (candidate["kind"] == "person" or kind == "person" or (choice == "person" and kind is None)):
        person = {"name": named["name"], "title": named["title"], "organization": organization,
                  "profile_url": named["where"]}
    else:
        person = {"name": clean_text(organization, 120) or candidate["name"], "title": "",
                  "organization": organization, "profile_url": read[0][0]}

    n = len(facts)
    said = f"{n} fact{'s' if n != 1 else ''} checked"
    if kind == "inbox":
        said += f", team inbox on {pages.domain_of(source)}"
    elif kind == "person":
        said += f", email on {pages.domain_of(source)}"
    else:
        said += ", no public email"
    await _say(emit_line, said, "done")
    logger.info(f"[outreach_facts] {len(read)} page(s), {n} fact(s), address: {kind or 'none'}")
    return {
        "status": "found",
        "person": person,
        "facts": facts,
        "sources": _sources([person["profile_url"]] + [f["url"] for f in facts] + [source], titles, fetched),
        "verified_email": email,
        "email_source_url": source if email else None,
        "email_source_kind": SOURCE_SEARCH if email else None,
        "address_kind": kind,
    }
