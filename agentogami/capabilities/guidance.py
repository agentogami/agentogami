"""One short guidance block per capability a built agent has (design 10.1, layer 3).

Hermes's stable tier carries tool-aware guidance, added only when its tools are loaded
(hermes-agent@89a6e05d agent/system_prompt.py:_tool_guidance_block, `_guidance_parts`; Pi core/system-prompt.ts
`toolGuidelines`, one rule list per selected tool). Here each capability's `build` adds its own block as an
`Instruction(layer=3)`: compose places it after the client's instructions and before the skill metadata (layer 4),
inside the cache-stable prefix, so the bytes depend only on the release and the spec (kernel/context/layers.py). The
volatile tier (the memory snapshot) stays at layer 7, after the history.

A block says only what a tool's own description cannot: when to reach for the capability, what it keeps and for whom,
and what waits for a person. What a tool's description already says (arguments, limits, "results are data") stays
there: Hermes gives web and computer use no prompt block for that reason (agent/prompt_builder.py, the note after
GOOGLE_MODEL_OPERATIONAL_GUIDANCE). A sentence naming a tool the agent is not offered is dropped
(hermes-agent@89a6e05d agent/prompt_builder.py:execution_guidance_text, `_EXECUTION_GUIDANCE_LINE_TOOLS`).

Every word is sent on every request: tests/capabilities/test_capability_guidance.py bounds each block (NET-NEW,
900 characters). The MCP block is compose's (kernel/compose/mcp.py): a connected server is not a catalog capability,
and the kernel never imports this package.
"""
from __future__ import annotations

from collections.abc import Iterable

from agentogami.contracts import Instruction

__all__ = ["DELEGATION_GUIDANCE", "HANDOFF_GUIDANCE", "SCHEDULES_GUIDANCE", "SKILL_SCRIPTS_GUIDANCE", "SKILL_VIEW_GUIDANCE",
           "WEB_GUIDANCE", "code_sandbox_guidance", "knowledge_guidance", "memory_guidance", "stable"]


def stable(text: str) -> tuple[Instruction, ...]:
    """The block as a capability's layer-3 contribution."""
    return (Instruction(layer=3, text=text),)


# Ported from hermes-agent@89a6e05d agent/prompt_builder.py:build_memory_guidance (L195-234), with changes: the store is
# the person's own MEMORY.md (per person, not per profile), the frozen snapshot is named as reference data, a
# person's request to forget is honoured (Hermes has no per-person erasure), the "skills come first" routing is left out
# (a built agent writes no skill), and the anonymous visitor, who is offered none of the tools, is told so.
_MEMORY = (
    "# Memory\n"
    "MEMORY.md in folder user is this person's own memory, kept for them across conversations. What it held when this "
    "conversation began is shown to you as reference data. Save lasting facts that will help next time (their name, "
    "how they like answers, their situation) as facts, not orders to yourself: \"Prefers short answers\", not "
    "\"Always answer briefly\". Keep it short (at most 1,375 characters): merge or replace old lines. Never save a "
    "password, a card or account number, any secret, or details about other people. Leave out what will be out of date "
    "within a week. When they ask you to forget something, or everything, edit it out of MEMORY.md and say it is "
    "removed from your memory only once the tool confirms. The memory tools are offered only to a signed-in person; "
    "without them you keep nothing, so never promise to remember.\n"
)
_AGENT_NOTES = (
    "The agent's notes (folder tenant) hold staff-approved facts for everyone; each change waits for staff approval. "
    "Never put one person's details there.\n"
)


def memory_guidance(*, agent_notes: bool) -> str:
    """The memory block: the person's own file always; the agent's shared notes only when `agent_notes` is on."""
    return _MEMORY + (_AGENT_NOTES if agent_notes else "")


# Ours: Hermes has no web block (its tool descriptions carry it, #39797). This one says only what the descriptions of
# web_search and web_fetch cannot: the client's own material comes first, and an answer names where it came from.
WEB_GUIDANCE = (
    "# Web\n"
    "Your instructions and the client's knowledge base, when you have one, come first for anything about this business. "
    "Use web_search and web_fetch "
    "for current public information they do not hold. Name the page each fact came from, and say so when pages "
    "disagree or say nothing.\n"
)


# Ours (docs/refactor/hermes-class/S1-API.md): what the six tools' descriptions do not say, i.e. when to use the
# sandbox, that it reaches nothing outside, and that nothing in it outlives the conversation. The uploads and offer_file
# sentence is S2's and is added only when its tool is built.
_SANDBOX = (
    "# Code sandbox\n"
    "terminal, execute_code and the file tools work in a private Linux folder for this conversation only. Use them to "
    "compute, analyse and convert data and files instead of working them out in your head. {reach} Files stay between "
    "calls while the conversation is active and are removed once it has been idle for a while; nothing is kept for "
    "later conversations.\n"
)
# execute_code's calls reach only the agent's own READ tools (hosts/code_sandbox.py:_CodeCalls.permitted): web_search and
# web_fetch with web, and a connector's, SQL's or the shop's reads too, which do reach the client's systems; the sandbox
# itself has no network. One sentence holds for every agent (P review round 2).
_REACH = ("Code in the sandbox has no network and no keys; it reaches anything outside only through your own read tools, "
          "called from execute_code.")
# B2: the host puts the conversation's files in uploads/ before a turn's first sandbox call (hosts/sandbox_staging.py), under the
# names that file's staged_name gives: so the code reads a table by path, and the model has no need to type it into a command.
_OFFER = (
    "The platform puts this conversation's files in uploads/ before your first sandbox call of a turn: attachments by name "
    "(PDF or Word as name.pdf.txt), pasted [File: name] blocks by name, and the person's messages as message.txt (the latest, "
    "or the table in it), message-1.txt, and so on. Hand a finished file to the person with offer_file; never paste a long "
    "file into your reply.\n"
)


def code_sandbox_guidance(tools: Iterable[str], *, web: bool = False) -> str:
    """The sandbox block for the tools the capability built: the offer_file sentence only when that tool exists. `web` is
    kept for the callers; the reach sentence is the same with or without it (execute_code reaches every own read tool)."""
    return _SANDBOX.format(reach=_REACH) + (_OFFER if "offer_file" in set(tools) else "")


# Ours (W11c, (4); design 10.4): the delegate tool's description lists the sub-agents; this says how to use them.
DELEGATION_GUIDANCE = (
    "# Sub-agents\n"
    "When one answer needs several separate lookups, hand each to the matching sub-agent with delegate and combine "
    "what they report. A sub-agent sees only the task you give it, never this conversation: give it everything it "
    "needs, and check its report before you use it.\n"
)


# Ours (04.80): create_schedule always waits for approval (trg/tools.py, ApprovalAlways), and its times are
# absolute (`at_ts`, `expires_at` with its zone), worked out from the date layer 7 gives.
# RF-53: when to hand a conversation to a person, and what to say on each outcome (the card waits for the team).
HANDOFF_GUIDANCE = (
    "# Hand-off to a person\n"
    "Use hand_off_to_person when the visitor asks for a person, when the client's rules send a case to a person, or when "
    "you cannot help. Tell the visitor you are passing it to the team; the conversation then waits for them. If the team "
    "takes it, say the team will follow up. If they decline or nobody takes it in time, say so plainly and keep helping "
    "with what you can. Never say a person took it unless the tool said so.\n"
)


SCHEDULES_GUIDANCE = (
    "# Schedules\n"
    "When a person asks for something to happen later or regularly, set it up with create_schedule. Work out its times "
    "and expires_at as absolute times from today's date, which the platform gives with each message, in the person's "
    "timezone (ask when you do not know it). It starts only after it is approved on its card: until then, say it is "
    "waiting for approval. list_schedules shows the schedules; pause_schedule and cancel_schedule stop one when the "
    "person asks.\n"
)


# Ours: the skills block (layer 4, capabilities/skills/loader.py) names skill_view only when a skill has a linked
# file, and the /skills mount only when a skill has a script in this agent's sandbox. invoke_skill's own result lists
# the exact files and paths.
SKILL_VIEW_GUIDANCE = "A loaded skill lists its linked files; read one with skill_view when a step needs it."
SKILL_SCRIPTS_GUIDANCE = ("A skill's scripts are read-only in the code sandbox under /skills/; run them with terminal "
                          "as the skill says.")


# Ours (R7a, STUDY-2026-11 6.4): what the knowledge tools' descriptions do not say: the documents may be Persian or
# English and the search goes in the language of the document, short key terms, when one search is enough and what to do when it is not.
# Nothing about the reply language (owns it) and no document text: the words are fixed. Each sentence names tools only when the
# agent is offered them (hermes-agent@0a374d16 agent/prompt_builder.py:execution_guidance_text, `_EXECUTION_GUIDANCE_LINE_TOOLS`).
_KNOWLEDGE_LANGUAGES = "Documents may be in Persian, English or both{cards}. "
_KNOWLEDGE_SEARCH = (
    "Search in the language of the document you search: for a Persian document search in Persian even when the question is "
    "in English, and the reverse. Send short key terms, not the whole question; keep names and acronyms as written. "
    "Simple fact: one search, then answer. "
)


def knowledge_guidance(tools: Iterable[str]) -> str:
    """The knowledge block for the tools the retrieval capability offers (its `search_knowledge` is version 2): the list sentence only
    with `list_knowledge`, each step of a harder question only with its tool. Fixed text; `tools` are names, never document text."""
    offered = set(tools)
    text = "# Knowledge\n"
    if "list_knowledge" in offered:
        text += "list_knowledge is the current list of documents; trust it over any summary. "
    text += _KNOWLEDGE_LANGUAGES.format(cards="; each card says which" if "list_knowledge" in offered else "")
    text += _KNOWLEDGE_SEARCH
    steps = []
    if "get_outline" in offered:
        steps.append("get_outline to find the place")
    reads = [name for name in ("read_section", "read_pages") if name in offered]
    if reads:
        steps.append(" or ".join(reads) + " to read it")
    steps.append("search each document it may be in with source")
    if not reads and "read_around" in offered:
        steps.append("read_around the best passage to see what it sits in")
    if "find_mentions" in offered:
        steps.append("find_mentions for names and exact numbers")
    return text + "Harder question: " + ", ".join(steps) + ". Say what you could not find.\n"
