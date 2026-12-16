"""
Every model id the service uses, and which task each one serves.

Model ids used to be scattered as literals across a dozen node modules, which
made "what are we actually paying for" an unanswerable question without a grep.
They live here now so a swap is one line and the cost of a change is visible.

Choosing per task rather than per provider: Anthropic where advising judgment
shows in the output a student reads, OpenAI's small tiers for the mechanical
extraction jobs where quality barely moves but cost moves a lot.
"""

# ── Anthropic ────────────────────────────────────────────────────────────────
# Sonnet 5 replaced Sonnet 4.6: $2/$10 per MTok against $3/$15. Note the list
# price is not the whole story, because Claude 4.7 and later tokenize to roughly
# 30% more tokens for the same text, so the real saving is nearer 13% than 33%.
SONNET = "claude-sonnet-5"
# Sonnet 5.5, used by two jobs (Poise's feedback and Beaker's first email,
# below); the rest of the app stays on Sonnet 5 until a check script shows the
# newer one is worth it.
SONNET_55 = "claude-sonnet-5-5"
# Haiku 5.5 replaced Haiku 4.5 on 2026-11-18: $0.10/$0.50 per MTok against
# $1/$5, and better at following instructions. Its tokenizer counts the same
# text as about 30% more tokens (so it is nearer 7.7x cheaper than 10x), which
# is why every Haiku call's max_tokens was raised by about a third. It accepts
# the forced tool calls tool_completion makes, and a forced call skips
# thinking; a plain call thinks by default (effort medium), so read replies by
# block type, never content[0]. It can decline on safety grounds with no
# server-side fallback: callers already treat "no usable answer" as a fallback.
HAIKU  = "claude-haiku-5-5"

# ── OpenAI ───────────────────────────────────────────────────────────────────
# $0.25/$2 and $0.05/$0.40 per MTok. Both are used only through
# app.llm.json_completion, which falls back to Anthropic when no key is set.
GPT_MINI = "gpt-5-mini"
GPT_NANO = "gpt-5-nano"
# OpenAI's newest of each size (pricing page, 2026-11-18), offered only in the
# chat's model picker: $2/$10, $1/$5 and $0.10/$0.50 per MTok.
GPT_SOL   = "gpt-6.2-sol"
GPT_TERRA = "gpt-6.1-terra"
GPT_LUNA  = "gpt-6-luna"

# ── Per-task assignments ─────────────────────────────────────────────────────
# Student-facing, judgment-heavy. Stays on Anthropic.
CHAT_MODEL              = SONNET

# The chat's model picker (src/lib/chatModels.js lists the same keys). Every
# student sees it; CHAT_DEFAULT is what they get until they pick. The newer
# models think by default, so they run at effort "low", Anthropic's documented
# starting point for chat (and the low reasoning effort on OpenAI's). A key the
# page sends that is not here gets the default. Opus was left out on purpose
# (the owner's call: more than advising needs).
CHAT_DEFAULT = "sonnet-5"
CHAT_MODELS = {
    "sonnet-5":      {"provider": "anthropic", "model": SONNET,    "label": "Sonnet 5",    "effort": None},
    "haiku-5-5":     {"provider": "anthropic", "model": HAIKU,     "label": "Haiku 5.5",   "effort": "low"},
    "sonnet-5-5":    {"provider": "anthropic", "model": SONNET_55, "label": "Sonnet 5.5",  "effort": "low"},
    "gpt-6-2-sol":   {"provider": "openai",    "model": GPT_SOL,   "label": "GPT-6.2 Sol", "effort": "low"},
    "gpt-6-1-terra": {"provider": "openai",    "model": GPT_TERRA, "label": "GPT-6.1 Terra", "effort": "low"},
    "gpt-6-luna":    {"provider": "openai",    "model": GPT_LUNA,  "label": "GPT-6 Luna",  "effort": "low"},
}
INTERVIEW_MODEL         = SONNET
INTAKE_EXTRACTION_MODEL = SONNET

# Mechanical extraction. OpenAI first, Anthropic as the fallback if the key is
# missing or the call fails, so neither job can be taken out by one provider.
PORTFOLIO_UPLOAD_MODEL    = GPT_MINI
PORTFOLIO_UPLOAD_FALLBACK = HAIKU

# Background memory: one sentence into a JSON blob, never shown as prose.
# The cheapest tier available is the right call here.
CHAT_SIGNALS_MODEL    = GPT_NANO
CHAT_SIGNALS_FALLBACK = HAIKU

# Agents. Beaker (outreach): the research runs web searches, so it gets the
# cheap tier (each search is $0.01 on top of tokens). The draft and the tone rewrites are what a professor reads, so they
# get the stronger model. A follow-up is two or three sentences.
# The research is an agent loop (outreach/graph.py): the model decides what to
# search, which page to open and when it has enough, so it needs the stronger
# model's judgement about whether a page really is the right person. It is
# capped (searches, opens, turns) per run.
# Nothing it submits is trusted as sent: links, facts, addresses and minors are
# all checked in code.
# Since Beaker v2 the agent loop serves only the named-person research.
OUTREACH_AGENT_MODEL    = SONNET
# The batch (Beaker v2) is a fixed pipeline instead (outreach/discover.py and
# facts.py): Haiku writes the searches, reads the results into 10 to 15
# candidates, and reads each picked candidate's pages for facts and addresses.
# Code checks every link, fact, name and address afterwards, as before.
OUTREACH_FIND_MODEL     = HAIKU
OUTREACH_FACTS_MODEL    = HAIKU
# The first email (draft.write_batch_draft): one Sonnet 5.5 pass per draft, no
# critique or revise, at low effort (it thinks by default). Sonnet 5.5 refuses
# a forced tool call, so it is asked for structured output instead, the way
# Poise's feedback is.
OUTREACH_DRAFT_MODEL    = SONNET_55
OUTREACH_DRAFT_EFFORT   = "low"
# The second reader of a draft (outreach/graph.py's critique), no longer used
# by new code: checks each sentence about the recipient against its fact, the
# ask, the voice.
OUTREACH_REVIEW_MODEL   = SONNET
# The tone rewrites, and the old forced-tool draft path (draft.write_draft and
# revise_draft, unused since v2), which needs a model that takes a forced tool.
OUTREACH_REWRITE_MODEL  = SONNET
OUTREACH_FOLLOWUP_MODEL = HAIKU

# Talon (the opportunity finder) splits its work like Beaker's research. The
# tiny model turns the brief into three searches, the small one reads the pages
# into listings under a strict schema (every link, date, amount and requirement
# is checked against the page in code afterwards), and Haiku writes the one
# line on why each find fits. No Sonnet: nothing here is prose someone else
# reads. FINDER_FALLBACK_MODEL is the Anthropic path when there is no OpenAI
# key or a call fails, and the model behind Anthropic's web search tool when no
# Tavily key can answer.
FINDER_QUERIES_MODEL  = GPT_NANO
FINDER_EXTRACT_MODEL  = GPT_MINI
FINDER_FIT_MODEL      = HAIKU
FINDER_FALLBACK_MODEL = HAIKU

# Quill (the essay owl) asks, points and flags; it never writes a word of an
# essay, so none of its three jobs is prose anyone else reads. The brainstorm
# is one short question a turn, the topic areas are a read of the record, and
# the review is a list of notes pinned to quotes from the draft. All three go
# through app.llm.tool_completion, and everything they return is checked in
# code (app/nodes/agents/essay/rules.py): a quote must be in the draft, and a
# line that rewrites, corrects or predicts is dropped. Haiku for all three; the
# review is the one where judgment shows (is there a point, is the student in
# their own essay), so if scripts/check_essay.py shows it missing those,
# OWL_REVIEW_MODEL = SONNET is the one-word change.
OWL_TALK_MODEL   = HAIKU
OWL_TOPICS_MODEL = HAIKU
OWL_REVIEW_MODEL = HAIKU

# Poise (the interview heron) runs the mock interview itself on ElevenLabs
# (its voice agent's own LLM, set on the ElevenLabs dashboard, billed there),
# so the only model call here is the written feedback afterwards: one call per
# mock, reading the whole transcript and scoring four rubric lines. It is the
# report a student studies, and it is three calls in a demo lifetime, so it
# gets the strongest model (about 4 cents a mock). Everything it returns is
# checked in code (app/nodes/agents/interview/rules.py): every quote must be in
# the student's own lines, and a line that scripts an answer or predicts an
# outcome is dropped. scripts/check_interview.py shows the cost of each call.
POISE_FEEDBACK_MODEL = SONNET_55

# Long-term memory (app/nodes/recall/): the student's own words, embedded and
# searched. OpenAI embeddings, so without an OpenAI key memory is simply off.
# The vector size is fixed by the student_memories table: changing either value
# means re-embedding every memory (each row records the model that made it).
MEMORY_EMBED_MODEL = "text-embedding-3-small"
MEMORY_EMBED_DIMS  = 1536
