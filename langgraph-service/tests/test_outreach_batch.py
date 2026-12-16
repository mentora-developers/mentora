"""
Beaker v2's batch: discovery and its candidate list (discover.py), one
candidate's pages, facts and address (facts.py), the one-pass Sonnet 5.5 draft
(draft.write_batch_draft), and the service around them (finds, batches, the
units they spend and give back, the per-find lock, the send caps), with every
guard of "What must not break" (.claude/BEAKER_V2_PLAN.md) held for batch
cards too.

Fakes only: pages are a table (pages.fetch_page), Tavily and the models are
scripted, the database is tests/fakedb.py. Nothing touches the network.

    python3 -m pytest tests/test_outreach_batch.py
"""
import asyncio
import copy
import inspect
import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest

from tests.memory_world import REAL_SLEEP, U, V  # noqa: E402  (first: it stubs the Supabase client)

import anthropic  # noqa: E402
import httpx  # noqa: E402

import app.llm as llm  # noqa: E402
from app import search_pool  # noqa: E402
from app.llm import ModelUnavailable  # noqa: E402
from app.models import OUTREACH_DRAFT_EFFORT, OUTREACH_DRAFT_MODEL, SONNET_55  # noqa: E402
from app.nodes.agents import google, usage  # noqa: E402
from app.nodes.agents.outreach import discover, draft, facts, pages, prompts, research  # noqa: E402
from app.nodes.agents.outreach.draft import DraftFailed  # noqa: E402
from tests import fakedb  # noqa: E402

EM = "—"
NOW = datetime(2026, 12, 9, 16, 0, tzinfo=timezone.utc)
NY = "America/New_York"


def run(coro):
    return asyncio.run(coro)


class Events(list):
    """An emit callback that keeps what it was sent."""

    async def __call__(self, event):
        self.append(event)

    def lines(self):
        return [(e["id"], e["status"], e["label"]) for e in self if e.get("type") == "progress"]


class Lines(list):
    """An emit_line callback: (label, status) for one candidate's line."""

    async def __call__(self, label, status):
        self.append((label, status))


def page(url, text, *, title="", emails=(), final_url=None):
    return pages.Page(url=url, final_url=final_url or url, title=title, text=text, emails=set(emails))


# ── The web: pages, Tavily and the Haiku calls ───────────────────────────────

PROFILE = "https://www.usf.edu/marine/people/lee"
RESEARCH_PAGE = "https://www.usf.edu/marine/lee-lab/research"
CONTACT = "https://www.usf.edu/marine/contact"
LEE_TEXT = ("Dr. Maria Lee is an Associate Professor of Marine Science at the University of South Florida. "
            "The Lee Lab studies how coral reefs recover after bleaching events in the Gulf of Mexico, using "
            "underwater sensors and long-term transect surveys. The lab hosts summer volunteers from local "
            "schools and runs a monthly reef monitoring workshop open to the public.")
RESEARCH_TEXT = ("Lee Lab research. Our current project measures coral recovery after bleaching with low-cost "
                 "temperature sensors placed on reefs near Tampa Bay. Results are shared with the Florida Fish and "
                 "Wildlife Conservation Commission and local schools through public reef monitoring days.")
CONTACT_TEXT = ("Contact the College of Marine Science. For general questions about our programs, outreach "
                "events and visits, write to the department office. We answer most messages within a week and can "
                "point students to the right lab or program coordinator for their question.")

HARBOR = "https://harborlab.org/about"
HARBOR_CONTACT = "https://harborlab.org/contact"
HARBOR_TEXT = ("Harbor Lab is a small nonprofit that restores seagrass beds in Tampa Bay with volunteers. Founded "
               "in 2019, Harbor Lab plants seagrass plugs every spring and trains students to monitor water "
               "clarity at five sites around the bay. Our team of six scientists works with local schools.")
HARBOR_CONTACT_TEXT = ("Contact Harbor Lab. Jane Doe, Founder and Executive Director, leads our restoration "
                       "program. For volunteering and general questions, email our team; for press, use the media "
                       "address. We read every message and reply within two weeks during the planting season.")


class Web:
    """Pages by URL, Tavily results by query, and the scripted Haiku calls.
    Records every fetch, search and prompt."""

    def __init__(self):
        self.pages = {}
        self.results = {}           # query -> results, or an Exception
        self.default_results = []
        self.fetched = []
        self.searched = []
        self.prompts = []
        self.replies = {}           # tool name -> reply (dict, None, or an Exception)
        self.configured = True

    async def fetch(self, url):
        self.fetched.append(url)
        got = self.pages.get(url)
        if isinstance(got, Exception):
            raise got
        return copy.deepcopy(got)

    async def search(self, query, *, blocked=None, count=10, client=None):
        self.searched.append(query)
        got = self.results.get(query, self.default_results)
        if isinstance(got, Exception):
            raise got
        bad = blocked or []
        return [r for r in copy.deepcopy(got)
                if not any(pages.domain_of(r["url"]).endswith(d) for d in bad)][:count]

    async def model(self, *, model, prompt, tool, max_tokens, label, system=None):
        self.prompts.append((tool["name"], prompt, model))
        reply = self.replies.get(tool["name"])
        if isinstance(reply, Exception):
            raise reply
        return copy.deepcopy(reply)


@pytest.fixture
def web(monkeypatch):
    world = Web()
    monkeypatch.setattr(pages, "fetch_page", world.fetch)
    monkeypatch.setattr(search_pool.tavily, "web_search", world.search)
    monkeypatch.setattr(search_pool.tavily, "configured", lambda: world.configured)
    monkeypatch.setattr(discover, "tool_completion", world.model)
    monkeypatch.setattr(facts, "tool_completion", world.model)
    return world


# ── clean_candidates_v2 ──────────────────────────────────────────────────────

def cand(**over):
    item = {"kind": "person", "name": "Dr. Maria Lee", "title": "Associate Professor",
            "organization": "University of South Florida", "why": "Studies coral recovery after bleaching.",
            "source_url": PROFILE, "source_title": "Maria Lee", "suggest": "person", "suggest_reason": "",
            "purpose_hint": "research"}
    item.update(over)
    return item


ALLOWED = {PROFILE, HARBOR, "https://mote.org/staff/ortiz", "https://www.ut.edu/ruiz", "https://rocketreach.co/lee",
           "http://www.usf.edu/insecure", "https://hs.example.edu/students/kim", "https://harborlab.org/team"}


def test_candidates_keep_only_returned_https_unblocked_links():
    raw = [
        cand(),
        cand(name="Dr. Sam Ortiz", source_url="https://made-up.example.org/ortiz"),   # never returned
        cand(name="Dr. Ana Ruiz", source_url="http://www.usf.edu/insecure"),         # not https
        cand(name="Dr. Lee Park", source_url="https://rocketreach.co/lee"),          # a contact scraper
        cand(name="Dr. Kim Wu", source_url=None),
        "junk",
    ]
    out = discover.clean_candidates_v2(raw, ALLOWED, exclude={}, limit=15)
    assert [c["name"] for c in out] == ["Dr. Maria Lee"]
    assert out[0] == {
        "index": 0, "kind": "person", "name": "Dr. Maria Lee", "title": "Associate Professor",
        "organization": "University of South Florida", "org_domain": "usf.edu",
        "why": "Studies coral recovery after bleaching.", "source_url": PROFILE, "source_title": "Maria Lee",
        "suggest": "person", "suggest_reason": "", "purpose_hint": "research",
    }


def test_candidates_drop_school_students_duplicates_and_the_board():
    raw = [
        cand(name="Kim Wu", title="High school junior", organization="Tampa Prep",
             source_url="https://hs.example.edu/students/kim"),
        cand(),
        cand(name="maria LEE", source_url="https://mote.org/staff/ortiz"),             # the same name again
        cand(name="Dr. Sam Ortiz", source_url="https://mote.org/staff/ortiz"),
        cand(name="Ana Ruiz", source_url="https://www.ut.edu/ruiz"),                  # on the board, as a key
        cand(kind="org", name="", organization="Harbor Lab", source_url=HARBOR, suggest="inbox"),
        cand(kind="org", name="", organization="Harbor Lab Team", source_url="https://harborlab.org/team"),
    ]
    out = discover.clean_candidates_v2(raw, ALLOWED, exclude={"names": {research._name_key("Dr. Ana Ruiz")},
                                                               "emails": {"mlee@usf.edu"}}, limit=15)
    assert [c["name"] or c["organization"] for c in out] == ["Dr. Maria Lee", "Dr. Sam Ortiz", "Harbor Lab"]
    assert [c["index"] for c in out] == [0, 1, 2]
    # The board's names may come as names too.
    out = discover.clean_candidates_v2(raw, ALLOWED, exclude={"names": {"Dr. Sam Ortiz", "Harbor Lab"}}, limit=15)
    assert [c["name"] or c["organization"] for c in out] == ["Dr. Maria Lee", "Ana Ruiz"]


def test_org_domain_comes_from_the_link_and_fields_are_cleaned():
    raw = [cand(kind="org", name="", organization=f"Harbor Lab {EM} Tampa", source_url=HARBOR, org_domain="evil.com",
                suggest="inbox", suggest_reason="", purpose_hint="bribery", why=f"Plants seagrass {EM} with teens.",
                index=7),
           cand(kind="person", name="", organization="Somewhere"),                    # a person needs a name
           cand(kind="org", name="", organization="", source_url="https://harborlab.org/team")]
    out = discover.clean_candidates_v2(raw, ALLOWED, exclude={}, limit=15)
    assert len(out) == 1
    org = out[0]
    assert org["index"] == 0 and org["org_domain"] == "harborlab.org" and org["name"] == ""
    assert EM not in org["organization"] + org["why"]
    assert org["suggest"] == "inbox" and org["suggest_reason"] == discover.DEFAULT_REASONS["inbox"]
    assert org["purpose_hint"] == discover.DEFAULT_PURPOSE
    # A person is always suggested as a person, with no reason line.
    person = discover.clean_candidates_v2([cand(suggest="inbox", suggest_reason="Go to the inbox")], ALLOWED,
                                          exclude={}, limit=15)[0]
    assert (person["suggest"], person["suggest_reason"]) == ("person", "")


def test_candidates_stop_at_the_cap():
    urls = {f"https://lab{n}.example.edu/people/p{n}" for n in range(20)}
    raw = [cand(name=f"Dr. Person Number{chr(97 + n)}", source_url=f"https://lab{n}.example.edu/people/p{n}")
           for n in range(20)]
    out = discover.clean_candidates_v2(raw, urls, exclude={}, limit=discover.FIND_MAX)
    assert len(out) == 15 == discover.FIND_MAX and [c["index"] for c in out] == list(range(15))


# ── discover ─────────────────────────────────────────────────────────────────

RECORD = """Name: Ada Chen
Year: currently grade 11, graduating 2028
Activities: Environmental Club, Science Olympiad
Considering majors: Marine Biology"""
GOAL = "I'm Ada Chen and I want marine biology labs near Tampa that take volunteers"


def results(*urls):
    return [{"title": f"Page {n}", "url": u, "snippet": f"About page {n}."} for n, u in enumerate(urls, start=1)]


def test_discover_runs_the_searches_at_once_and_names_candidates_by_result(web):
    web.replies["submit_searches"] = {"queries": ["coral reef lab Tampa volunteers", "Ada Chen marine labs",
                                                  "marine science faculty Tampa", "seagrass nonprofit Tampa Bay"]}
    web.default_results = results(PROFILE, HARBOR, "https://mote.org/staff/ortiz")
    web.replies["submit_candidates"] = {"candidates": [
        {**cand(), "result": 1},
        {**cand(kind="org", name="", organization="Harbor Lab", suggest="inbox"), "result": 2},
        {**cand(name="Dr. Sam Ortiz", source_url="https://invented.example.org"), "result": 99},   # no such result
        {**cand(name="Dr. Ana Ruiz", source_url="https://mote.org/staff/ortiz")},                 # no result number
    ]}
    emitted = Events()
    out = run(discover.discover(GOAL, record_text=RECORD, exclude={"names": set(), "emails": set()}, emit=emitted))
    assert [(c["name"] or c["organization"], c["source_url"]) for c in out] == [("Dr. Maria Lee", PROFILE),
                                                                                 ("Harbor Lab", HARBOR)]
    assert len(web.searched) == discover.DISCOVERY_QUERIES
    # The student's name reaches no search and no prompt.
    assert all("Ada" not in q and "Chen" not in q for q in web.searched)
    assert all("Ada" not in p and "Chen" not in p for _, p, _ in web.prompts)
    assert ("pick", "done", "Found 2 people and organizations") in emitted.lines()
    assert {line for line, _, _ in emitted.lines()} >= {"plan", "search-1", "search-4", "pick"}


def test_queries_fall_back_to_the_goal_when_the_model_fails(web):
    web.replies["submit_searches"] = ModelUnavailable("down")
    queries = run(discover.write_queries("Marine biology labs near Tampa", record_text=RECORD))
    assert queries[0] == "Marine biology labs near Tampa"
    assert "Marine biology labs near Tampa faculty" in queries and len(queries) >= 3
    assert all(len(q) <= discover.QUERY_CHARS for q in queries)


def test_no_search_or_no_reader_means_none_and_no_results_means_empty(web, monkeypatch):
    web.replies["submit_searches"] = {"queries": ["coral reef lab Tampa"]}
    web.default_results = SystemError("unused")
    web.results = {q: search_pool.SearchUnavailable("out") for q in
                   ["coral reef lab Tampa", "Marine biology labs near Tampa", "Marine biology labs near Tampa faculty",
                    "Marine biology labs near Tampa team"]}

    async def no_anthropic(**kw):
        raise ModelUnavailable("down")
    monkeypatch.setattr(discover, "search_completion", no_anthropic)
    assert run(discover.discover("Marine biology labs near Tampa", record_text=RECORD, exclude={},
                                 emit=Events())) is None

    web.results = {}
    web.default_results = []
    assert run(discover.discover("Marine biology labs near Tampa", record_text=RECORD, exclude={},
                                 emit=Events())) == []

    web.default_results = results(PROFILE)
    web.replies["submit_candidates"] = ModelUnavailable("down")
    assert run(discover.discover("Marine biology labs near Tampa", record_text=RECORD, exclude={},
                                 emit=Events())) is None


def test_without_tavily_anthropics_search_keeps_only_what_it_returned(web, monkeypatch):
    web.configured = False
    web.replies["submit_searches"] = {"queries": ["coral reef lab Tampa"]}

    async def anthropic_search(**kw):
        await kw["on_event"]({"type": "search", "query": "coral reef lab Tampa"})
        await kw["on_event"]({"type": "results", "count": 1, "domains": ["usf.edu"]})
        return ({"results": [{"url": PROFILE, "title": "Lee"}, {"url": "https://invented.example.org",
                                                                  "title": "Made up"}]},
                {PROFILE}, {"searches": 1, "errors": 0})
    monkeypatch.setattr(discover, "search_completion", anthropic_search)
    web.replies["submit_candidates"] = {"candidates": [{**cand(), "result": 1}, {**cand(name="Dr. Bo Lin"),
                                                                                  "result": 2}]}
    out = run(discover.discover("Marine biology labs near Tampa", record_text=RECORD, exclude={}, emit=Events()))
    assert [c["source_url"] for c in out] == [PROFILE]
    assert not web.searched


# ── The team inbox rule ──────────────────────────────────────────────────────

def harbor_contact(*emails, url=HARBOR_CONTACT, final_url=None):
    return page(url, HARBOR_CONTACT_TEXT, emails=emails, final_url=final_url)


def test_a_role_address_on_the_organizations_own_page_is_a_team_inbox():
    p = harbor_contact("info@harborlab.org", "careers@harborlab.org", "webmaster@harborlab.org",
                       "jane.doe@harborlab.org")
    assert facts.inbox_ok("info@harborlab.org", p, "harborlab.org")
    assert facts.inbox_ok("INFO@harborlab.org", p, "harborlab.org")
    assert facts.inbox_address(p, "harborlab.org") == "info@harborlab.org"
    assert facts.inbox_address(harbor_contact("careers@harborlab.org", "webmaster@harborlab.org"),
                               "harborlab.org") == "careers@harborlab.org"
    # A subdomain of the organization's own domain counts.
    p = page("https://www.usf.edu/marine/contact", CONTACT_TEXT, emails={"marine-info@cms.usf.edu"})
    assert facts.inbox_address(p, "usf.edu") == "marine-info@cms.usf.edu"


@pytest.mark.parametrize("address, where, final_url, org_domain", [
    ("info@harborlab.org", "https://directory.example.com/harbor", None, "harborlab.org"),   # another site's page
    ("info@otherlab.org", HARBOR_CONTACT, None, "harborlab.org"),                           # another domain
    ("info@gmail.com", "https://gmail.com/contact", None, "gmail.com"),                     # free mail
    ("jane.doe@harborlab.org", HARBOR_CONTACT, None, "harborlab.org"),                      # a person's own
    ("noreply@harborlab.org", HARBOR_CONTACT, None, "harborlab.org"),                       # a machine's
    ("webmaster@harborlab.org", HARBOR_CONTACT, None, "harborlab.org"),
    ("info@harborlab.org", HARBOR_CONTACT, "https://elsewhere.com/contact", "harborlab.org"),   # redirected away
])
def test_the_inbox_rule_refuses(address, where, final_url, org_domain):
    p = harbor_contact(address, url=where, final_url=final_url)
    assert not facts.inbox_ok(address, p, org_domain)
    assert facts.inbox_address(p, org_domain) is None


def test_an_inbox_is_never_guessed():
    p = harbor_contact("jane.doe@harborlab.org")
    assert not facts.inbox_ok("info@harborlab.org", p, "harborlab.org")      # not on the page
    assert facts.inbox_address(p, "harborlab.org") is None
    assert facts.inbox_address(None, "harborlab.org") is None


# ── research_candidate ───────────────────────────────────────────────────────

LEE = {"index": 0, "kind": "person", "name": "Dr. Maria Lee", "title": "Associate Professor",
       "organization": "University of South Florida", "org_domain": "usf.edu", "why": "Coral recovery.",
       "source_url": PROFILE, "source_title": "Maria Lee", "suggest": "person", "suggest_reason": "",
       "purpose_hint": "research"}
HARBOR_ORG = {"index": 1, "kind": "org", "name": "", "title": "", "organization": "Harbor Lab",
              "org_domain": "harborlab.org", "why": "Restores seagrass.", "source_url": HARBOR,
              "source_title": "About", "suggest": "inbox", "suggest_reason": "A small team reads its inbox.",
              "purpose_hint": "informational"}
GOOD_FACT = {"text": "The Lee Lab studies how coral reefs recover after bleaching events.", "url": PROFILE}


def lee_reply(**over):
    reply = {"recipient_kind": "professional",
             "person": {"name": "Maria Lee", "title": "Associate Professor of Marine Science",
                        "organization": "University of South Florida"},
             "named_contact": {"name": "", "title": ""},
             "facts": [GOOD_FACT,
                       {"text": "Her current project measures coral recovery with low-cost temperature sensors.",
                        "url": RESEARCH_PAGE},
                       {"text": "She won the Nobel Prize for quantum gravity in Stockholm.", "url": PROFILE},
                       {"text": "The lab studies coral recovery after bleaching.", "url": "https://made-up.example.org"}],
             "emails": [{"address": "mlee@usf.edu", "url": PROFILE}]}
    reply.update(over)
    return reply


def lee_web(web, *, profile_emails=("mlee@usf.edu",), contact_emails=()):
    web.pages[PROFILE] = page(PROFILE, LEE_TEXT, title="Maria Lee", emails=profile_emails)
    web.pages[RESEARCH_PAGE] = page(RESEARCH_PAGE, RESEARCH_TEXT, title="Lee Lab research")
    web.pages[CONTACT] = page(CONTACT, CONTACT_TEXT, title="Contact", emails=contact_emails)
    web.default_results = [{"title": "Lee Lab research", "url": RESEARCH_PAGE, "snippet": ""},
                           {"title": "Contact", "url": CONTACT, "snippet": ""},
                           {"title": "Elsewhere", "url": "https://other.example.org/lee", "snippet": ""}]
    web.replies["submit_facts"] = lee_reply()


def test_a_person_is_found_with_checked_facts_and_their_own_address(web):
    lee_web(web)
    lines = Lines()
    out = run(facts.research_candidate(LEE, choice="person", emit_line=lines))
    assert out["status"] == "found"
    assert out["person"] == {"name": "Maria Lee", "title": "Associate Professor of Marine Science",
                             "organization": "University of South Florida", "profile_url": PROFILE}
    # The fact its page does not bear out, and the one citing a page never read, are gone.
    assert [f["url"] for f in out["facts"]] == [PROFILE, RESEARCH_PAGE]
    assert all(f["title"] for f in out["facts"])
    assert (out["verified_email"], out["email_source_url"], out["email_source_kind"], out["address_kind"]) == (
        "mlee@usf.edu", PROFILE, research.SOURCE_SEARCH, "person")
    assert {s["url"] for s in out["sources"]} == {PROFILE, RESEARCH_PAGE}
    # One extra search, and only pages on the candidate's own site were read.
    assert web.searched == ["Dr. Maria Lee University of South Florida email"]
    assert "https://other.example.org/lee" not in web.fetched
    assert len({u for u in web.fetched}) <= facts.PAGES_PER_CANDIDATE
    assert lines[-1] == ("2 facts checked, email on usf.edu", "done")
    assert all(len(label) <= research.LABEL_CHARS and EM not in label for label, _ in lines)


def test_pages_about_someone_else_are_not_found(web):
    lee_web(web)
    web.replies["submit_facts"] = lee_reply(person={"name": "Dr. John Smith", "title": "Professor",
                                                    "organization": "USF"})
    out = run(facts.research_candidate(LEE, choice="person", emit_line=Lines()))
    assert out == {"status": "not_found", "message": facts.SOMEONE_ELSE}


def test_a_name_no_page_read_shows_is_not_trusted(web):
    lee_web(web)
    web.pages[PROFILE] = page(PROFILE, LEE_TEXT.replace("Maria Lee", "the professor"), emails=())
    web.pages[RESEARCH_PAGE] = page(RESEARCH_PAGE, RESEARCH_TEXT.replace("Lee Lab", "The lab"))
    out = run(facts.research_candidate(LEE, choice="person", emit_line=Lines()))
    assert out["status"] == "not_found"


def test_no_supported_fact_means_not_found(web):
    lee_web(web)
    web.replies["submit_facts"] = lee_reply(facts=[
        {"text": "She won the Nobel Prize for quantum gravity in Stockholm.", "url": PROFILE}])
    out = run(facts.research_candidate(LEE, choice="person", emit_line=Lines()))
    assert out == {"status": "not_found", "message": facts.NO_FACTS}


def test_no_published_address_is_none_and_a_guess_is_never_kept(web):
    lee_web(web, profile_emails=())
    out = run(facts.research_candidate(LEE, choice="person", emit_line=Lines()))
    assert out["status"] == "found"
    assert (out["verified_email"], out["email_source_url"], out["email_source_kind"], out["address_kind"]) == (
        None, None, None, None)


def test_with_no_personal_address_the_team_inbox_is_offered_instead(web):
    lee_web(web, profile_emails=(), contact_emails=("marine-info@usf.edu", "webmaster@usf.edu"))
    out = run(facts.research_candidate(LEE, choice="person", emit_line=Lines()))
    assert (out["verified_email"], out["email_source_url"], out["address_kind"]) == (
        "marine-info@usf.edu", CONTACT, "inbox")
    assert out["person"]["name"] == "Maria Lee"                       # still written to her, through the inbox


def test_an_office_address_is_never_taken_as_a_persons(web):
    lee_web(web, profile_emails=("admissions@usf.edu",))
    web.replies["submit_facts"] = lee_reply(emails=[{"address": "admissions@usf.edu", "url": PROFILE}])
    out = run(facts.research_candidate(LEE, choice="person", emit_line=Lines()))
    assert out["address_kind"] != "person"


def org_web(web, *, contact_emails=("info@harborlab.org", "jane.doe@harborlab.org")):
    web.pages[HARBOR] = page(HARBOR, HARBOR_TEXT, title="About Harbor Lab")
    web.pages[HARBOR_CONTACT] = page(HARBOR_CONTACT, HARBOR_CONTACT_TEXT, title="Contact", emails=contact_emails)
    web.default_results = [{"title": "Contact", "url": HARBOR_CONTACT, "snippet": ""}]
    web.replies["submit_facts"] = {
        "recipient_kind": "professional", "person": {"name": "", "title": "", "organization": "Harbor Lab"},
        "named_contact": {"name": "Jane Doe", "title": "Founder and Executive Director"},
        "facts": [{"text": "Harbor Lab plants seagrass plugs every spring with volunteers.", "url": HARBOR}],
        "emails": [{"address": "info@harborlab.org", "url": HARBOR_CONTACT},
                   {"address": "jane.doe@harborlab.org", "url": HARBOR_CONTACT}]}


def test_an_organization_through_its_team_inbox(web):
    org_web(web)
    out = run(facts.research_candidate(HARBOR_ORG, choice="inbox", emit_line=Lines()))
    assert (out["verified_email"], out["address_kind"], out["email_source_kind"]) == (
        "info@harborlab.org", "inbox", research.SOURCE_SEARCH)
    assert out["person"]["name"] == "Harbor Lab" and out["person"]["organization"] == "Harbor Lab"
    assert web.searched == ["Harbor Lab contact"]
    # The draft is told it writes to a team.
    assert prompts.TEAM_LINE in prompts.recipient_block(out)


def test_an_organizations_named_contact_when_the_student_picks_a_person(web):
    org_web(web)
    out = run(facts.research_candidate(HARBOR_ORG, choice="person", emit_line=Lines()))
    assert (out["verified_email"], out["address_kind"]) == ("jane.doe@harborlab.org", "person")
    assert out["person"] == {"name": "Jane Doe", "title": "Founder and Executive Director",
                             "organization": "Harbor Lab", "profile_url": HARBOR_CONTACT}
    # No inbox published: the inbox pick falls back to the named person.
    org_web(web, contact_emails=("jane.doe@harborlab.org",))
    out = run(facts.research_candidate(HARBOR_ORG, choice="inbox", emit_line=Lines()))
    assert (out["verified_email"], out["address_kind"]) == ("jane.doe@harborlab.org", "person")


def test_a_contact_no_page_names_is_dropped(web):
    org_web(web, contact_emails=("info@harborlab.org",))
    web.replies["submit_facts"]["named_contact"] = {"name": "Rob Invented", "title": "CEO"}
    out = run(facts.research_candidate(HARBOR_ORG, choice="person", emit_line=Lines()))
    assert out["person"]["name"] == "Harbor Lab" and out["address_kind"] == "inbox"


def test_minors_and_private_people_are_refused(web):
    lee_web(web)
    web.replies["submit_facts"] = lee_reply(recipient_kind="minor")
    out = run(facts.research_candidate(LEE, choice="person", emit_line=Lines()))
    assert out == research.refusal(research.REFUSE_MINOR)
    web.replies["submit_facts"] = lee_reply(person={"name": "Maria Lee", "title": "High school junior",
                                                    "organization": "Tampa High School"})
    out = run(facts.research_candidate(LEE, choice="person", emit_line=Lines()))
    assert out["reason"] == research.REFUSE_MINOR


def test_a_page_that_redirected_off_site_is_not_read(web):
    lee_web(web)
    web.pages[PROFILE] = page(PROFILE, LEE_TEXT, emails={"mlee@usf.edu"}, final_url="https://elsewhere.com/lee")
    web.default_results = []
    out = run(facts.research_candidate(LEE, choice="person", emit_line=Lines()))
    assert out == {"status": "not_found", "message": facts.NO_PAGE}
    assert not web.prompts


@pytest.mark.parametrize("trouble", ["model_down", "model_junk", "fetch_crash", "bad_candidate"])
def test_research_candidate_never_raises(web, trouble):
    lee_web(web)
    candidate = LEE
    if trouble == "model_down":
        web.replies["submit_facts"] = ModelUnavailable("down")
    elif trouble == "model_junk":
        web.replies["submit_facts"] = None
    elif trouble == "fetch_crash":
        web.pages[PROFILE] = RuntimeError("boom")
    else:
        candidate = {**LEE, "source_url": "http://www.usf.edu/lee"}

    async def broken_line(label, status):
        raise RuntimeError("the stream is gone")
    out = run(facts.research_candidate(candidate, choice="person", emit_line=broken_line))
    assert out["status"] == "not_found" and isinstance(out["message"], str) and out["message"]


# ── write_batch_draft ────────────────────────────────────────────────────────

FOUND = {
    "status": "found",
    "person": {"name": "Maria Lee", "title": "Associate Professor", "organization": "University of South Florida",
               "profile_url": PROFILE},
    "facts": [{"text": "The Lee Lab studies how coral reefs recover after bleaching events.", "url": PROFILE,
               "title": "Maria Lee"}],
    "sources": [{"url": PROFILE, "title": "Maria Lee", "domain": "usf.edu"}],
    "verified_email": "mlee@usf.edu", "email_source_url": PROFILE, "email_source_kind": "search",
    "address_kind": "person",
}
BODY = ("Dear Dr. Lee,\n\nI'm a junior at a public high school near Tampa, and I read that the Lee Lab studies how "
        "coral reefs recover after bleaching events. In my environmental club I test water at three spots along "
        "our bay, so I'd love to understand how your team measures recovery.\n\nWould you be open to answering one "
        "or two questions by email about how a high school student could start learning this work? I know many "
        "labs cannot host students my age, so a pointer to an outreach program would help just as much.\n\n"
        "Thank you,\nAda")
CLAIM = {"text": "the Lee Lab studies how coral reefs recover after bleaching events", "source_url": PROFILE}


def email(**over):
    out = {"safety_stop": False, "subject": "High school student with a question about coral recovery",
           "body": BODY, "claims": [CLAIM, {"text": "the Lee Lab studies", "source_url": "https://made-up.example.org"}],
           "facts_to_verify": ["Check how to address Dr. Lee"]}
    out.update(over)
    return out


class Sonnet:
    """llm._anthropic.messages.create, scripted: each reply is a dict (the
    JSON the model writes), an Exception, or a (stop_reason, dict) pair."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    async def create(self, **kw):
        self.calls.append(kw)
        reply = self.replies.pop(0) if self.replies else email()
        if isinstance(reply, Exception):
            raise reply
        stop, value = reply if isinstance(reply, tuple) else ("end_turn", reply)
        content = [NS(type="thinking", thinking=""), NS(type="text", text=json.dumps(value))]
        return NS(content=content, stop_reason=stop, model=kw["model"],
                  usage=NS(input_tokens=100, output_tokens=50, cache_read_input_tokens=0,
                           cache_creation_input_tokens=0))


@pytest.fixture
def sonnet(monkeypatch):
    def install(*replies):
        fake = Sonnet(*replies)
        monkeypatch.setattr(llm, "_anthropic", NS(messages=NS(create=fake.create)))
        return fake
    return install


def write(emit=None, research_data=FOUND, **over):
    args = dict(research=research_data, record_text=RECORD, student_name="Ada Chen", grade="11", purpose="research",
                voice="warm", length="brief", student_note="I test nitrate levels with my club.", emit=emit)
    args.update(over)
    return run(draft.write_batch_draft(**args))


def test_one_structured_call_with_the_shared_prefix_cached(sonnet):
    fake = sonnet(email())
    emitted = Events()
    out = write(emit=emitted)
    assert set(out) == {"subject", "body", "claims", "facts_to_verify"}
    assert out["claims"] == [CLAIM]                                 # the made-up source is gone
    assert out["body"].endswith("Thank you,\nAda")
    (call,) = fake.calls
    assert call["model"] == OUTREACH_DRAFT_MODEL == SONNET_55
    assert "tools" not in call and "tool_choice" not in call        # Sonnet 5.5 refuses a forced tool
    body = call["extra_body"]
    assert body["output_config"] == {"effort": OUTREACH_DRAFT_EFFORT,
                                     "format": {"type": "json_schema", "schema": prompts.draft_schema()}}
    assert body["fallbacks"] == "default" and call["extra_headers"] == {"anthropic-beta": draft.FALLBACK_BETA}
    # DRAFT_SYSTEM, then the student with the cache mark; the recipient after, in the message.
    system = call["system"]
    assert system[0] == {"type": "text", "text": prompts.DRAFT_SYSTEM}
    assert system[1]["cache_control"] == {"type": "ephemeral"} and "nitrate" in system[1]["text"]
    assert "Sign with their first name only: Ada" in system[1]["text"]
    assert "a junior (11th grade)" in system[1]["text"]
    message = call["messages"][0]["content"]
    assert FOUND["facts"][0]["text"] in message and prompts.DRAFT_SYSTEM not in message
    assert all(FOUND["facts"][0]["text"] not in block["text"] for block in system)
    assert [line for line, _, _ in emitted.lines()] == ["draft", "draft"]
    assert emitted.lines()[-1] == ("draft", "done",
                                   f"Draft written, {draft.word_count(BODY)} words, 1 detail tied to sources")


def test_drafts_in_a_batch_share_the_cached_prefix_and_it_is_long_enough(sonnet):
    fake = sonnet(email(), email())
    other = {**FOUND, "person": {**FOUND["person"], "name": "Sam Ortiz"},
             "facts": [{"text": "Sam Ortiz leads the reef restoration volunteer program.", "url": PROFILE}]}
    write()
    write(research_data=other)
    first, second = fake.calls
    assert first["system"] == second["system"]
    assert first["messages"] != second["messages"]
    # Sonnet 5.5 caches a prefix of 512 tokens or more; four characters a
    # token is generous for English, so this is well past it.
    assert len("".join(block["text"] for block in first["system"])) >= 4 * 1024


def test_a_draft_that_breaks_a_rule_gets_one_repair(sonnet):
    fake = sonnet(email(body=BODY.replace("Thank you", "Call me at 813-555-0142. Thank you")), email())
    out = write()
    assert out["body"] == BODY and len(fake.calls) == 2
    assert "YOUR LAST ATTEMPT COULD NOT BE USED" in fake.calls[1]["messages"][0]["content"]
    assert "phone number" in fake.calls[1]["messages"][0]["content"]
    assert "reply with the whole email as JSON" in fake.calls[1]["messages"][0]["content"]
    assert fake.calls[0]["system"] == fake.calls[1]["system"]      # the repair reads the cache too


def test_two_bad_drafts_fail_after_exactly_two_calls(sonnet):
    bad = email(body="Dear Dr. Lee, [Your Name] here.")
    fake = sonnet(bad, ("refusal", {}))
    emitted = Events()
    with pytest.raises(DraftFailed) as info:
        write(emit=emitted)
    assert info.value.message == draft.COULD_NOT_WRITE and len(fake.calls) == 2
    assert emitted.lines()[-1][:2] == ("draft", "failed")


def test_a_safety_stop_ends_it_at_once(sonnet):
    fake = sonnet(email(safety_stop=True, subject="", body=""))
    with pytest.raises(DraftFailed) as info:
        write()
    assert info.value.message == draft.SAFETY_STOP and len(fake.calls) == 1


def test_an_unreachable_model_is_draft_failed(sonnet):
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    sonnet(anthropic.APIConnectionError(request=request))
    with pytest.raises(DraftFailed) as info:
        write()
    assert info.value.message == draft.UNAVAILABLE


def test_a_refused_fallback_beta_is_sent_once_without_it(sonnet):
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    refused_beta = anthropic.BadRequestError("no such beta", response=httpx.Response(400, request=request), body=None)
    fake = sonnet(refused_beta, email())
    write()
    assert len(fake.calls) == 2
    assert "fallbacks" not in fake.calls[1]["extra_body"] and "extra_headers" not in fake.calls[1]


def test_a_bad_purpose_is_refused_before_any_call(sonnet):
    fake = sonnet()
    with pytest.raises(DraftFailed):
        write(purpose="sales")
    assert not fake.calls


def test_the_draft_schema_is_strict_and_has_no_question():
    schema = prompts.draft_schema()

    def walk(node):
        if isinstance(node, dict):
            if node.get("type") == "object":
                assert node["additionalProperties"] is False
                assert set(node["required"]) == set(node["properties"])
            for value in node.values():
                walk(value)
    walk(schema)
    assert set(schema["properties"]) == {"safety_stop", "subject", "body", "claims", "facts_to_verify"}
    assert schema == prompts.strict_schema(prompts.draft_tool(False)["input_schema"])
    assert research._strict is prompts.strict_schema                  # Talon's research uses the same one


def test_no_em_dash_or_middle_dot_in_any_new_prompt():
    texts = [prompts.DISCOVER_QUERIES_PROMPT, prompts.DISCOVER_SEARCH_PROMPT, prompts.CANDIDATES_PROMPT,
             prompts.FACTS_PROMPT, prompts.BATCH_STUDENT, prompts.BATCH_RECIPIENT, prompts.TEAM_LINE,
             prompts.INBOX_LINE, json.dumps(prompts.CANDIDATES_TOOL), json.dumps(prompts.FACTS_TOOL),
             *discover.DEFAULT_REASONS.values(), facts.NO_PAGE, facts.NO_FACTS, facts.SOMEONE_ELSE,
             facts.UNREADABLE, draft.NO_REPLY]
    for text in texts:
        assert EM not in text and "·" not in text and "\\u2014" not in text


# ── The service: finds, batches, units, the lock, the send caps ──────────────
#
# Against the contract (spec section 3.4): service.find, get_find, draft_batch,
# status and send, with discover.discover, facts.research_candidate and
# draft.write_batch_draft scripted.

from app.nodes.agents.outreach import service as svc  # noqa: E402
from app.nodes.agents.outreach.service import AgentError  # noqa: E402

PEOPLE = [
    {"index": n, "kind": "person", "name": f"Dr. Person {chr(65 + n)}ster", "title": "Professor",
     "organization": "University of South Florida", "org_domain": "usf.edu", "why": "Studies reefs.",
     "source_url": f"https://www.usf.edu/people/p{n}", "source_title": "Profile", "suggest": "person",
     "suggest_reason": "", "purpose_hint": "research"}
    for n in range(12)
]


def found_for(candidate):
    address = f"p{candidate['index']}@usf.edu"
    return {**FOUND, "person": {"name": candidate["name"], "title": "Professor",
                                "organization": candidate["organization"], "profile_url": candidate["source_url"]},
            "verified_email": address, "email_source_url": candidate["source_url"]}


def drafted_email(research_data):
    last = research_data["person"]["name"].split()[-1]
    return {"subject": "High school student with a reef question", "body": BODY.replace("Dr. Lee", f"Dr. {last}"),
            "claims": [], "facts_to_verify": ["Check the greeting"]}


class Batch:
    """Scripted discovery, research and drafting, plus Gmail, over the fake
    database."""

    def __init__(self, world):
        self.w = world
        self.db = world.db
        self.now = NOW
        self.people = copy.deepcopy(PEOPLE)
        self.fail = {}              # candidate index -> what research_candidate returns, or "draft" to fail the draft
        self.pause = 0.0
        self.calls = {"discover": [], "research": [], "draft": [], "send": []}

    async def discover(self, goal, *, record_text, exclude, emit, names=None):
        self.calls["discover"].append({"goal": goal, "exclude": exclude, "names": names})
        if self.pause:
            await REAL_SLEEP(self.pause)
        people = self.people
        return copy.deepcopy(people) if isinstance(people, list) else people

    async def research_candidate(self, candidate, *, choice, emit_line):
        self.calls["research"].append((candidate["index"], choice))
        if self.pause:
            await REAL_SLEEP(self.pause)
        failure = self.fail.get(candidate["index"])
        if isinstance(failure, dict):
            return copy.deepcopy(failure)
        return found_for(candidate)

    async def write_batch_draft(self, **kw):
        self.calls["draft"].append(kw)
        name = kw["research"]["person"]["name"]
        index = next(p["index"] for p in PEOPLE if p["name"] == name)
        if self.fail.get(index) == "draft":
            raise DraftFailed(draft.COULD_NOT_WRITE)
        return drafted_email(kw["research"])

    async def access_token(self, user_id):
        return "ya29.token", "ada@gmail.com"

    async def send(self, user_id, *, to, subject, body, thread_id=None, in_reply_to=None, from_name=None):
        self.calls["send"].append(to)
        n = len(self.calls["send"])
        return {"gmail_message_id": f"msg-{n}", "gmail_thread_id": thread_id or f"thread-{n}",
                "message_id_header": f"<m{n}@mail.gmail.com>", "from_email": "ada@gmail.com"}

    def used(self, kind, uid=U):
        return sum(r["used"] for r in self.db.t["agent_usage"] if r["user_id"] == uid and r["kind"] == kind)

    def spend(self, kind, n, uid=U, bucket="all"):
        self.db.t["agent_usage"].append({"user_id": uid, "agent": "outreach", "kind": kind, "bucket": bucket,
                                         "used": n})

    def connect(self, uid=U):
        self.db.t["google_connections"].append({
            "user_id": uid, "google_email": "ada@gmail.com", "scope": google.GMAIL_SEND_SCOPE,
            "refresh_token_enc": "encrypted", "connected_at": NOW.isoformat(), "updated_at": NOW.isoformat()})

    def finds(self, uid=U):
        return [r for r in self.db.t["outreach_finds"] if r["user_id"] == uid]

    def cards(self, uid=U):
        return [r for r in self.db.t["outreach_contacts"] if r["user_id"] == uid]


@pytest.fixture
def bt(w, monkeypatch):
    fake = Batch(w)
    w.db.t.setdefault("outreach_finds", [])
    if "outreach_finds" not in fakedb.DEFAULTS:
        monkeypatch.setitem(fakedb.DEFAULTS, "outreach_finds", {"status": "searching", "purpose_hint": None,
                                                                 "candidates": []})
        monkeypatch.setitem(fakedb.NOW_DEFAULTS, "outreach_finds", ("updated_at",))
    monkeypatch.setattr(svc, "_now", lambda: fake.now)
    monkeypatch.setattr(usage, "_now", lambda: fake.now)
    monkeypatch.setattr(discover, "discover", fake.discover)
    monkeypatch.setattr(facts, "research_candidate", fake.research_candidate)
    monkeypatch.setattr(draft, "write_batch_draft", fake.write_batch_draft)
    for name, stand_in in (("discover", fake.discover), ("research_candidate", fake.research_candidate),
                           ("write_batch_draft", fake.write_batch_draft)):
        if inspect.iscoroutinefunction(getattr(svc, name, None)):
            monkeypatch.setattr(svc, name, stand_in)            # in case the service imported the function itself
    monkeypatch.setattr(google, "is_configured", lambda: True)
    monkeypatch.setattr(google, "access_token", fake.access_token)
    monkeypatch.setattr(google, "send", fake.send)
    return fake


def refused(coro) -> AgentError:
    with pytest.raises(AgentError) as info:
        run(coro)
    return info.value


def a_find(bt, uid=U) -> dict:
    out = run(svc.find(uid, {"goal": "Marine biology labs near Tampa"}, Events()))
    assert "find" in out, out
    return out["find"]


def picks(*indexes, choice="person"):
    return {"picks": [{"index": i, "choice": choice} for i in indexes], "purpose": "research", "voice": "warm",
            "length": "brief", "note": ""}


def test_a_find_spends_one_unit_and_keeps_its_candidates(w, bt):
    found = a_find(bt)
    assert bt.used("find") == 1 and len(bt.calls["discover"]) == 1
    assert found["status"] == "ready" and [c["name"] for c in found["candidates"]] == [p["name"] for p in PEOPLE]
    assert bt.finds()[0]["status"] == "ready"


@pytest.mark.parametrize("outcome", [None, [], PEOPLE[:2]])
def test_a_find_with_too_few_people_is_given_back_once(w, bt, outcome):
    a_find(bt)                                           # one find already spent
    bt.people = copy.deepcopy(outcome)
    out = run(svc.find(U, {"goal": "Marine biology labs near Tampa"}, Events()))
    assert out.get("refunded") is True and "error" in out
    assert bt.used("find") == 1                          # the first stays spent, the second came back once
    assert bt.finds()[-1]["status"] == "refunded"


def test_a_third_find_is_refused_before_any_search(w, bt):
    bt.spend("find", 2)
    err = refused(svc.find(U, {"goal": "Marine biology labs near Tampa"}, Events()))
    assert (err.status, err.code) == (429, "NO_FINDS") and not bt.calls["discover"]
    assert bt.used("find") == 2


def test_a_bad_goal_is_refused_before_anything_is_spent(w, bt):
    for goal in ("short", "x" * (discover.GOAL_MAX + 1)):
        err = refused(svc.find(U, {"goal": goal}, Events()))
        assert (err.status, err.code) == (400, "bad_goal")
    assert bt.used("find") == 0 and not bt.calls["discover"]


def test_a_batch_spends_one_draft_per_pick_and_gives_back_each_failure_once(w, bt):
    found = a_find(bt)
    bt.fail = {1: {"status": "not_found", "message": facts.NO_FACTS}, 2: "draft"}
    events = Events()
    out = run(svc.draft_batch(U, found["id"], picks(0, 1, 2, 3), events))
    assert (out["drafted"], out["failed"], out["refunded"]) == (2, 2, 2)
    assert bt.used("draft") == 2
    cards = bt.cards()
    assert len(cards) == 2
    for card in cards:
        assert card["find_id"] == found["id"] and card["stage"] == "drafted" and card["created_by"] == "agent"
        assert card["address_kind"] == "person" and card["email"].endswith("@usf.edu")
    by_index = {e["index"]: e for e in events if e.get("event") == "card"}
    assert by_index[0]["status"] == "drafted" and by_index[0]["contact_id"]
    assert by_index[1]["status"] == "failed" and by_index[2]["status"] == "failed"
    got = run(svc.get_find(U, found["id"]))
    got = got.get("find", got)
    assert got["id"] == found["id"] and got["cards"]["0"]["status"] == "drafted" and "1" not in got["cards"]
    # The batch is done: nothing in it is drafted (or paid for) twice.
    err = refused(svc.draft_batch(U, found["id"], picks(0), Events()))
    assert (err.status, err.code) == (409, "find_not_ready")
    assert bt.used("draft") == 2


def test_a_batch_where_every_pick_failed_can_be_tried_again(w, bt):
    found = a_find(bt)
    bt.fail = {0: {"status": "not_found", "message": facts.NO_FACTS}, 1: "draft"}
    out = run(svc.draft_batch(U, found["id"], picks(0, 1), Events()))
    assert (out["drafted"], out["failed"], out["refunded"]) == (0, 2, 2) and bt.used("draft") == 0
    bt.fail = {}
    out = run(svc.draft_batch(U, found["id"], picks(0), Events()))
    assert out["drafted"] == 1 and bt.used("draft") == 1


def test_not_enough_drafts_is_refused_before_any_spend(w, bt):
    found = a_find(bt)
    bt.spend("draft", 18)
    err = refused(svc.draft_batch(U, found["id"], picks(0, 1, 2), Events()))
    assert (err.status, err.code) == (429, "NO_DRAFTS")
    assert bt.used("draft") == 18 and not bt.calls["research"]


@pytest.mark.parametrize("body", [
    picks(), picks(0, 0), picks(99), picks(*range(11)),
    {**picks(0), "purpose": "sales"},
])
def test_bad_picks_are_refused_before_any_spend(w, bt, body):
    found = a_find(bt)
    err = refused(svc.draft_batch(U, found["id"], body, Events()))
    assert err.status == 400 and err.code in ("bad_picks", "bad_purpose")
    assert bt.used("draft") == 0 and not bt.calls["research"]


def test_another_students_find_is_not_found(w, bt):
    found = a_find(bt)
    err = refused(svc.draft_batch(V, found["id"], picks(0), Events()))
    assert err.status == 404
    err = refused(svc.get_find(V, found["id"]))
    assert err.status == 404


def test_one_batch_at_a_time_per_find(w, bt):
    found = a_find(bt)
    bt.pause = 0.05

    async def both():
        first = asyncio.create_task(svc.draft_batch(U, found["id"], picks(0), Events()))
        await REAL_SLEEP(0.01)
        try:
            await svc.draft_batch(U, found["id"], picks(1), Events())
        except AgentError as exc:
            second = exc
        else:
            second = None
        return await first, second

    first, second = run(both())
    assert first["drafted"] == 1
    assert second is not None and (second.status, second.code) == (409, "busy")
    assert bt.used("draft") == 1


def card_to_send(bt, n, uid=U, **over):
    address = f"p{n}@usf.edu"
    row = {**fakedb.DEFAULTS["outreach_contacts"], "id": str(uuid.uuid4()), "user_id": uid, "name": f"Dr. Person {n}",
           "stage": "drafted", "created_at": NOW.isoformat(), "updated_at": NOW.isoformat(),
           "created_by": "agent", "email": address, "email_source_url": PROFILE, "purpose": "research",
           "voice": "warm", "length": "brief", "subject": "High school student with a reef question", "body": BODY,
           "research": {**FOUND, "verified_email": address}, "find_id": None, "address_kind": "person",
           "position": 0, **over}
    bt.db.t["outreach_contacts"].append(row)
    return row


def send_first(uid, card, to=None):
    return svc.send(uid, card["id"], {"kind": "first", "to": to or card["email"], "subject": card["subject"],
                                      "body": card["body"]}, NY)


def test_ten_first_emails_in_all(w, bt):
    bt.connect()
    bt.spend("send_total", 10)
    card = card_to_send(bt, 1)
    err = refused(send_first(U, card))
    assert err.status == 429 and err.message == "That's the 10 emails this demo allows."
    assert not bt.calls["send"]


def test_ten_sends_a_day(w, bt):
    bt.connect()
    bt.spend("send", 10, bucket=NOW.date().isoformat())
    card = card_to_send(bt, 1)
    err = refused(send_first(U, card))
    assert err.status == 429 and err.message == "That's 10 today. Send the rest tomorrow."
    assert not bt.calls["send"]
    bt.now = NOW + timedelta(days=1)
    out = run(send_first(U, card))
    assert out["contact"]["stage"] == "sent" and bt.used("send_total") == 1


def test_batch_cards_keep_the_old_send_guards(w, bt):
    bt.connect()
    first = card_to_send(bt, 1)
    run(send_first(U, first))
    # One first email per recipient, whatever card it is on.
    again = card_to_send(bt, 2, email="p1@usf.edu", research={**FOUND, "verified_email": "p1@usf.edu"})
    err = refused(send_first(U, again, to="P1@usf.edu"))
    assert (err.status, err.code) == (409, "already_emailed")
    # A personal mailbox only when it is the verified one.
    card = card_to_send(bt, 3)
    err = refused(send_first(U, card, to="maria.lee@gmail.com"))
    assert (err.status, err.code) == (422, "personal_address")
    assert bt.calls["send"] == ["p1@usf.edu"]


# ── Held in code after the review (2026-12-09) ───────────────────────────────
# Each of these was a way round the promise (nothing about a recipient is
# invented, the student's name never reaches a search) that a test now pins.

@pytest.fixture
def finds_table(w, monkeypatch):
    w.db.t.setdefault("outreach_finds", [])
    if "outreach_finds" not in fakedb.DEFAULTS:
        monkeypatch.setitem(fakedb.DEFAULTS, "outreach_finds", {"status": "searching", "purpose_hint": None,
                                                                 "candidates": [], "picks": []})
        monkeypatch.setitem(fakedb.NOW_DEFAULTS, "outreach_finds", ("updated_at",))
    svc._WORKING.clear()
    yield w
    svc._WORKING.clear()


@pytest.mark.parametrize("full_name, goal", [
    ("Ada Chen", "I'm Ada Chen, a junior. I want marine biology labs near Tampa that take volunteers"),
    ("Ada Chen", "I'm Ada and I want marine biology labs near Tampa that take volunteers"),     # a first name alone
    ("Ada Chen", "ADA CHEN here, looking for marine biology labs near Tampa that take volunteers"),
])
def test_the_students_name_never_reaches_a_search_or_a_prompt_through_find(finds_table, web, full_name, goal):
    # The real find and the real discover: the service hands discover a
    # record that has lost its Name line, so the name must come from the
    # profile, and the goal (the student's, or the chat advisor's) is where
    # it hides.
    finds_table.profile["full_name"] = full_name
    web.replies["submit_searches"] = {"queries": ["marine biology labs Tampa volunteers"]}
    web.default_results = results(PROFILE, HARBOR, "https://mote.org/staff/ortiz")
    web.replies["submit_candidates"] = {"candidates": [
        {**cand(), "result": 1}, {**cand(kind="org", name="", organization="Harbor Lab"), "result": 2}]}
    events = Events()
    run(svc.find(U, {"goal": goal}, events))
    assert len(web.searched) == discover.DISCOVERY_QUERIES
    said = web.searched + [p for _, p, _ in web.prompts] + [e.get("label") or "" for e in events]
    for text in said:
        assert "ada" not in text.lower() and "chen" not in text.lower(), text
    # The fallback queries are built from the goal too: still no name.
    assert any("marine" in q for q in web.searched[1:])


def test_discover_takes_the_name_from_the_caller_when_the_record_has_lost_it(web):
    web.replies["submit_searches"] = None                             # every query from the goal
    web.default_results = results(PROFILE)
    web.replies["submit_candidates"] = {"candidates": []}
    run(discover.discover("I'm Ada Chen, I want marine biology labs near Tampa", record_text="Year: grade 11",
                          exclude={}, emit=Events(), names=["Ada Chen"]))
    assert web.searched and not any("Ada" in q or "Chen" in q for q in web.searched)
    assert not any("Ada" in p for _, p, _ in web.prompts)


@pytest.mark.parametrize("text", [
    # True sentences of the page with something new added: a grant, a date, an allegation.
    "The Lee Lab studies how coral reefs recover after bleaching events and has received a $2 million "
    "National Science Foundation grant.",
    "Dr. Lee leads the Lee Lab, which studies how coral reefs recover after bleaching events, and was awarded "
    "tenure in 2021.",
    "The Lee Lab studies how coral reefs recover after bleaching events in the Gulf of Mexico and the lab was "
    "shut down in 2023 after a misconduct investigation.",
    "The Lee Lab studies how coral reefs recover after bleaching events and was fired in 2019 for fraud.",
    "The Lee Lab does not study how coral reefs recover after bleaching events in the Gulf of Mexico.",
    "The Lee Lab no longer hosts summer volunteers from local schools.",
])
def test_a_fact_with_an_invented_clause_is_not_borne_out(web, text):
    assert not research.fact_supported(text, LEE_TEXT, names=("Maria Lee", "University of South Florida"))
    lee_web(web)
    web.replies["submit_facts"] = lee_reply(facts=[GOOD_FACT, {"text": text, "url": PROFILE}])
    out = run(facts.research_candidate(LEE, choice="person", emit_line=Lines()))
    assert out["status"] == "found" and [f["text"] for f in out["facts"]] == [GOOD_FACT["text"]]


def test_a_fair_paraphrase_of_the_page_is_still_borne_out():
    names = ("Maria Lee", "University of South Florida")
    for text in ("The Lee Lab studies how coral reefs recover after bleaching events.",
                 "Dr. Lee's lab studies coral reef recovery after bleaching in the Gulf of Mexico.",
                 "The lab hosts summer volunteers from local schools."):
        assert research.fact_supported(text, LEE_TEXT, names=names), text


def test_an_organizations_named_contact_never_gets_a_colleagues_address(web):
    team = ("Meet the Harbor Lab team. Jane Doe is our Founder and Executive Director and leads the restoration "
            "program that plants seagrass plugs in Tampa Bay each spring. Bob Smith is our Treasurer and keeps the "
            "books for the nonprofit; you can reach Bob at bsmith@harborlab.org. Our volunteers come from local "
            "schools and monitor water clarity at five sites.")
    web.pages[HARBOR] = page(HARBOR, team, title="Team", emails={"bsmith@harborlab.org"})
    web.default_results = []
    web.replies["submit_facts"] = {
        "recipient_kind": "professional", "person": {"name": "", "title": "", "organization": "Harbor Lab"},
        "named_contact": {"name": "Jane Doe", "title": "Founder and Executive Director"},
        "facts": [{"text": "Harbor Lab plants seagrass plugs in Tampa Bay each spring.", "url": HARBOR}],
        "emails": [{"address": "bsmith@harborlab.org", "url": HARBOR}]}
    out = run(facts.research_candidate(HARBOR_ORG, choice="person", emit_line=Lines()))
    assert out["status"] == "found" and out["verified_email"] != "bsmith@harborlab.org"
    assert out["verified_email"] is None and out["address_kind"] is None


def test_a_persons_pick_never_falls_back_to_a_university_office(web):
    lee_web(web, profile_emails=())
    office = "https://www.usf.edu/admissions/contact"
    web.pages[office] = page(office, "Contact USF Admissions. Questions about applying, campus visits, deadlines "
                             "and financial aid for prospective undergraduate students should be sent to our office, "
                             "and we reply within a week during the busy season of the year.", title="Admissions",
                             emails={"admissions@usf.edu", "info@usf.edu"})
    web.default_results = [{"title": "Admissions contact", "url": office, "snippet": ""}]
    web.replies["submit_facts"] = lee_reply(emails=[{"address": "admissions@usf.edu", "url": office},
                                                    {"address": "info@usf.edu", "url": office}])
    out = run(facts.research_candidate(LEE, choice="person", emit_line=Lines()))
    assert out["status"] == "found" and out["verified_email"] is None and out["address_kind"] is None


@pytest.mark.parametrize("local", ["press", "media", "sales", "marketing", "hr", "giving", "alumni", "registrar",
                                   "help", "support", "admin", "development", "communications"])
def test_offices_that_answer_someone_else_are_never_a_team_inbox(local):
    address = f"{local}@harborlab.org"
    p = harbor_contact(address)
    assert not facts.inbox_ok(address, p, "harborlab.org")
    assert not facts.inbox_ok(address, p, "harborlab.org", candidate=HARBOR_ORG)


@pytest.mark.parametrize("source, inbox, who, choice", [
    ("https://www.tampabay.com/news/2026/maria-lee/", "news@tampabay.com", "person", "person"),
    ("https://www.tampabay.com/news/2026/maria-lee/", "info@tampabay.com", "person", "person"),
    ("https://www.volunteermatch.org/search/org123.html", "info@volunteermatch.org", "org", "inbox"),
])
def test_a_site_that_writes_about_the_recipient_has_no_inbox_for_them(web, source, inbox, who, choice):
    text = LEE_TEXT if who == "person" else HARBOR_TEXT
    web.pages[source] = page(source, text, title="Story", emails=(inbox,))
    web.default_results = []
    candidate = dict(LEE if who == "person" else HARBOR_ORG, source_url=source, org_domain=pages.site_of(source))
    fact = GOOD_FACT["text"] if who == "person" else "Harbor Lab plants seagrass plugs every spring with volunteers."
    reply = lee_reply() if who == "person" else copy.deepcopy(web.replies.get("submit_facts") or {})
    reply.update({"recipient_kind": "professional", "facts": [{"text": fact, "url": source}],
                  "emails": [{"address": inbox, "url": source}]})
    if who == "org":
        reply.update({"person": {"name": "", "title": "", "organization": "Harbor Lab"},
                      "named_contact": {"name": "", "title": ""}})
    web.replies["submit_facts"] = reply
    out = run(facts.research_candidate(candidate, choice=choice, emit_line=Lines()))
    assert out["status"] == "found" and out["verified_email"] is None and out["address_kind"] is None


def test_an_inbox_needs_a_site_the_candidate_plausibly_owns():
    assert facts.owns_site("harborlab.org", HARBOR_ORG)
    assert facts.owns_site("usf.edu", LEE)
    assert facts.owns_site("mote.org", {"organization": "Mote Marine Laboratory", "name": ""})
    assert not facts.owns_site("tampabay.com", LEE)
    assert not facts.owns_site("volunteermatch.org", HARBOR_ORG)
    assert not facts.owns_site("someblog.com", HARBOR_ORG)


@pytest.mark.parametrize("a, b", [
    ("https://alice.github.io/", "https://bob.github.io/contact"),
    ("https://harbor.wordpress.com/about", "https://otherlab.wordpress.com/contact"),
    ("https://harbor.wixsite.com/lab", "https://other.wixsite.com/lab"),
    ("https://www.pinellas.k12.fl.us/", "https://www.hillsborough.k12.fl.us/"),
])
def test_two_users_of_one_shared_host_are_two_sites(a, b):
    assert pages.site_of(a) != pages.site_of(b)
    assert pages.site_of(a) not in ("github.io", "wordpress.com", "wixsite.com", "k12.fl.us", "fl.us")
    assert pages.site_of("https://biology.usf.edu/x") == pages.site_of("https://www.usf.edu/y") == "usf.edu"


def test_a_neighbour_on_a_shared_host_is_never_read_as_the_candidates_own(web):
    mine, theirs = "https://marialee.github.io/", "https://boblab.github.io/contact"
    web.pages[mine] = page(mine, LEE_TEXT, title="Maria Lee")
    web.pages[theirs] = page(theirs, "Bob's lab studies freshwater algae in Lake Okeechobee and takes summer "
                             "volunteers from local schools. Email mlee@boblab.github.io or info@boblab.github.io "
                             "for anything about the lab, its projects or its monthly open days for the public.",
                             title="Contact", emails={"mlee@boblab.github.io", "info@boblab.github.io"})
    web.default_results = [{"title": "Contact", "url": theirs, "snippet": ""}]
    web.replies["submit_facts"] = lee_reply(
        facts=[{"text": "The Lee Lab studies how coral reefs recover after bleaching events.", "url": mine},
               {"text": "Bob's lab studies freshwater algae in Lake Okeechobee.", "url": theirs}],
        emails=[{"address": "mlee@boblab.github.io", "url": theirs}, {"address": "info@boblab.github.io", "url": theirs}])
    candidate = dict(LEE, source_url=mine, org_domain=pages.site_of(mine))
    out = run(facts.research_candidate(candidate, choice="person", emit_line=Lines()))
    assert theirs not in web.fetched
    assert out["status"] == "found" and [f["url"] for f in out["facts"]] == [mine]
    assert out["verified_email"] is None
