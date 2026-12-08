"""One guidance block per capability a built agent actually has, in the stable part of its prompt.

Each capability contributes its own block through `CapabilityParts.instructions` at layer 3 (design 10.1: after the
client's instructions, before the skill metadata, inside the cache-stable prefix). The attacks: a block appears exactly
when its capability is built and never otherwise; a line naming a tool the agent is not offered is dropped (Hermes
`execution_guidance_text`); the volatile memory snapshot never moves into the stable part (on the real host, in
test_memory_pg_host.py). Every block is bounded, because it is sent on every request.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import BaseModel

from agentogami.capabilities import guidance
from agentogami.contracts import AgentSpec, ApprovalNever, CapabilityParts, EffectClass, ToolBinding, ToolSpec
from agentogami.kernel.compose.capabilities import CapabilityBuildContext


class _Secrets:
    async def resolve(self, ref):
        raise AssertionError("no secret is read at build")


def _context(config, **ports):
    return CapabilityBuildContext(config=config, binding={}, env="test", models={}, secrets=_Secrets(),
                                  root=Path("."), **ports)


def _memory(notes):
    from agentogami.capabilities.memory.descriptor import MemoryConfig, MemoryDescriptor
    return MemoryDescriptor(port=object()).build(_context(MemoryConfig(agent_notes=notes)))


def _web():
    from agentogami.capabilities.web.descriptor import WebConfig, WebDescriptor
    return WebDescriptor().build(_context(WebConfig()))


def _sandbox(web=False):
    from agentogami.capabilities.code_sandbox.descriptor import CodeSandboxConfig, descriptor
    return descriptor.build(_context(CodeSandboxConfig(), _with_web=web))


def _delegation():
    from agentogami.capabilities.delegation.config import DelegationConfig
    from agentogami.capabilities.delegation.descriptor import descriptor
    return descriptor.build(_context(DelegationConfig()))


def _schedules():
    from agentogami.capabilities.trg.descriptor import TriggersConfig, descriptor
    return descriptor.build(_context(TriggersConfig(), store=object()))


def _knowledge(tools=None, backend=None, **extra):
    """R7a: the retrieval capability over a local index (a backend with the structure and reading methods) and `tools`, or without."""
    from types import SimpleNamespace

    from test_retrieval_structure_tools import Library

    from agentogami.capabilities.retrieval.descriptor import RetrievalDescriptor
    config = {"index": "manuals", **({} if tools is None else {"tools": tools}), **extra}
    descriptor = RetrievalDescriptor(retrievers={"manuals": backend if backend is not None else Library({"a" * 16: "Alpha"})})
    return descriptor.build(SimpleNamespace(config=config, binding={}))


BUILT = {"memory": lambda: _memory(False), "agent_notes": lambda: _memory(True), "web": _web,
         "code_sandbox": _sandbox, "delegation": _delegation, "trg": _schedules,
         "knowledge_basic": lambda: _knowledge("basic"), "knowledge_full": lambda: _knowledge("full")}
HEADINGS = {"memory": "# Memory", "agent_notes": "# Memory", "web": "# Web", "code_sandbox": "# Code sandbox",
            "delegation": "# Sub-agents", "trg": "# Schedules", "knowledge_basic": "# Knowledge", "knowledge_full": "# Knowledge"}


def _texts(parts: CapabilityParts) -> list[str]:
    assert all(item.layer == 3 for item in parts.instructions), "guidance is stable layer-3 text"
    return [item.text for item in parts.instructions]


@pytest.mark.parametrize("capability", sorted(BUILT))
def test_each_capability_contributes_its_own_block_and_no_other(capability):
    texts = _texts(BUILT[capability]())
    assert len(texts) == 1, texts
    [text] = texts
    assert text.startswith(HEADINGS[capability] + "\n"), text
    others = {heading for heading in HEADINGS.values() if heading != HEADINGS[capability]}
    assert not [heading for heading in others if heading in text]


def test_a_capability_without_a_block_contributes_none():
    """The brain's own exec (and retrieval, knowledge and the rest) keep their bytes: guidance is only where a block exists."""
    from agentogami.capabilities.exec.descriptor import ExecConfig, descriptor
    assert descriptor.build(_context(ExecConfig(timeout_s=60.0))).instructions == ()


def test_person_only_memory_never_mentions_agent_notes_and_agent_notes_add_the_staff_rule():
    person, shared = _texts(_memory(False))[0], _texts(_memory(True))[0]
    for text in (person, shared):
        assert "MEMORY.md" in text and "forget" in text
        # Hermes build_memory_guidance: facts, not instructions to itself
        assert '"Prefers short answers", not "Always answer briefly"' in text
        # an anonymous visitor is offered no memory tool: the block says so instead of promising memory
        assert "offered only to a signed-in person" in text
    assert "tenant" not in person and "staff" not in person
    assert "folder tenant" in shared and "approv" in shared


def test_the_memory_block_states_the_cap_what_never_to_save_and_how_forgetting_is_confirmed():
    """Review S3: the reviewer's wording. The file is the person's own across conversations, never "read by no one else"
    (staff erase it, and the agent reads it); the cap is Hermes's USER cap (1,375); secrets, card or account numbers
    and other people's details are never saved; forgetting is said done only once the tool confirms."""
    text = _texts(_memory(False))[0]
    for sentence in ("MEMORY.md in folder user is this person's own memory, kept for them across conversations.",
                     "Keep it short (at most 1,375 characters)",
                     "Never save a password, a card or account number, any secret, or details about other people.",
                     "Leave out what will be out of date within a week.",
                     "When they ask you to forget something, or everything, edit it out of MEMORY.md and say it is removed "
                     "from your memory only once the tool confirms."):
        assert sentence in " ".join(text.split()), sentence
    assert "read by no one else" not in text


def test_the_web_block_puts_the_knowledge_base_first_only_when_there_is_one():
    assert ("Your instructions and the client's knowledge base, when you have one, come first for anything about this "
            "business.") in " ".join(_texts(_web())[0].split())

class _Path(BaseModel):
    path: str


async def _noop(action, context):
    return None


def test_the_sandbox_block_names_offer_file_and_uploads_only_when_offer_file_is_a_tool(monkeypatch):
    """S2 adds `offer_file` and the person's uploads in uploads/; while that tool is not built the block never names
    them (Hermes drops a guidance line whose tool is absent)."""
    from agentogami.capabilities.code_sandbox import tools as sandbox_tools
    real = sandbox_tools.make_tools
    without = tuple(binding for binding in real(None) if binding.spec.name != "offer_file")
    offer = ToolBinding(spec=ToolSpec(name="offer_file", version="1", input_model=_Path, effect=EffectClass.READ,
                                      scopes=frozenset({"tools.execute"}), approval=ApprovalNever()), fn=_noop)
    monkeypatch.setattr(sandbox_tools, "make_tools", lambda port: without)
    text = _texts(_sandbox())[0]
    assert "no network" in text and "terminal" in text
    assert "offer_file" not in text and "uploads/" not in text
    assert "numpy" not in text, "review S4: the terminal tool's own description names the libraries"
    monkeypatch.setattr(sandbox_tools, "make_tools", lambda port: (*without, offer))
    offered = _texts(_sandbox())[0]
    assert "offer_file" in offered and "uploads/" in offered


def test_the_sandbox_block_says_code_reaches_outside_only_through_the_read_tools():
    """Review S3 (rounds 1 and 2): execute_code's calls reach the agent's own READ tools (hosts/code_sandbox.py:
    _CodeCalls.permitted): web_search and web_fetch with web, and a connector's or the shop's reads, which reach the
    client's systems. So one sentence, true for every agent, and no claim that code never reaches the client's systems."""
    sentence = ("Code in the sandbox has no network and no keys; it reaches anything outside only through your own read "
                "tools, called from execute_code.")
    for text in (_texts(_sandbox())[0], _texts(_sandbox(web=True))[0]):
        flat = " ".join(text.split())
        assert sentence in flat
        assert "client's systems" not in flat


def test_the_knowledge_block_is_present_only_when_the_extended_tools_are_really_offered():
    """R7a (STUDY-2026-11 6.4): a local index with `tools` basic or full has ONE block; no `tools` (today's two tools) and a
    hosted index, whatever `tools` says (it keeps two tools), have none, so their prompts keep their bytes."""
    from pathlib import Path

    from agentogami.capabilities.retrieval.descriptor import RetrievalConfig, RetrievalDescriptor
    from test_retrieval_structure_tools import PlainBackend
    assert len(_texts(_knowledge("basic"))) == 1 and len(_texts(_knowledge("full"))) == 1
    assert _knowledge(None).instructions == ()
    assert _knowledge(None, sources=("s1",), top_k=5).instructions == ()
    for tools in ("basic", "full"):
        assert _knowledge(tools, backend=PlainBackend()).instructions == (), "a backend without the structure methods has two tools"
        from agentogami.capabilities.retrieval.http import HttpRetriever
        assert _knowledge(tools, backend=HttpRetriever(None, timeout_s=5)).instructions == (), "a hosted index has two tools"
    # a hosted index by deploy binding, `tools: full` set
    from agentogami.hosts.client import load_client
    from agentogami.kernel.compose import DeploySpec
    from agentogami.testing.conformance.composition import PlaceholderSecrets
    from agentogami.testing.reference.harness import CLIENT_ROOT
    raw = load_client(CLIENT_ROOT, "dev").deploy.model_dump(mode="json")
    raw["capabilities"] = {"retrieval": {"indexes": {"manuals": {"scheme": "https", "host": "rag.test",
                                                                   "credential": {"secret": "retrieval-key"}, "timeout_s": 30}}}}
    deploy = DeploySpec.model_validate(raw)
    context = CapabilityBuildContext(config=RetrievalConfig(index="manuals", tools="full"),
                                     binding=deploy.capabilities["retrieval"].model_dump(mode="json"), env="test", models={},
                                     secrets=PlaceholderSecrets(), root=Path(CLIENT_ROOT))
    assert RetrievalDescriptor().build(context).instructions == ()


def test_the_knowledge_block_is_fixed_text_that_names_only_the_tools_that_are_offered_and_not_the_reply_language():
    basic, full = _texts(_knowledge("basic"))[0], _texts(_knowledge("full"))[0]
    for text, tools in ((basic, {"read_around"}), (full, {"list_knowledge", "get_outline", "find_mentions", "read_section", "read_pages"})):
        assert text.startswith("# Knowledge\n") and "Persian" in text and "short key terms" in text and "Say what you could not find." in text
        named = {name for name in ("list_knowledge", "get_outline", "find_mentions", "read_section", "read_pages", "read_around",
                                   "fetch_passage", "search_knowledge") if name in text}
        assert named <= tools | {"search_knowledge"}, named
        assert "reply" not in text.lower() and "answer in" not in text.lower(), " owns the language of the reply"
    assert "list_knowledge" not in basic and "find_mentions" not in basic and "get_outline" not in basic
    assert "read_around" in basic and "read_around" not in full
    # the full variant is the study's draft (6.4)
    assert " ".join(full.split()) == (
        "# Knowledge list_knowledge is the current list of documents; trust it over any summary. Documents may be in Persian, English or "
        "both; each card says which. Search in the language of the document you search: for a Persian document search in Persian even "
        "when the question is in English, and the reverse. Send short key terms, not the whole question; keep names and acronyms as "
        "written. Simple fact: one search, then answer. Harder question: get_outline to find the place, read_section or read_pages to "
        "read it, search each document it may be in with source, find_mentions for names and exact numbers. Say what you could not find.")


def test_a_sentence_naming_a_tool_that_is_not_offered_is_dropped():
    """guidance.py's rule (hermes `execution_guidance_text`): the block follows the tools built, e.g. a backend with the structure
    methods but not the reading ones offers no read_section, read_pages or read_around."""
    from agentogami.capabilities.guidance import knowledge_guidance
    only_search = knowledge_guidance([])
    assert not any(name in only_search for name in ("list_knowledge", "get_outline", "find_mentions", "read_section", "read_pages", "read_around"))
    no_reading = knowledge_guidance(["list_knowledge", "get_outline", "find_mentions"])
    assert "read_section" not in no_reading and "read_pages" not in no_reading and "read_around" not in no_reading
    assert "get_outline to find the place, search each document" in no_reading
    assert "find_mentions" not in knowledge_guidance(["list_knowledge", "get_outline", "read_pages"])
    assert "or read_pages" not in knowledge_guidance(["read_pages"]) and "read_pages to read it" in knowledge_guidance(["read_pages"])


def test_every_block_is_short():
    """Every word is sent on every request. NET-NEW bound: 900 characters (about 225 tokens) per block, 1,000 for memory
    with the agent's notes (the review's required wording); the measured sizes are in the item P commits."""
    for name, build in BUILT.items():
        for text in _texts(build()):
            assert len(text) <= (1000 if name == "agent_notes" else 900), (name, len(text))
    from agentogami.kernel.compose.mcp import MCP_GUIDANCE
    assert len(MCP_GUIDANCE) <= 900
    assert len(guidance.SKILL_VIEW_GUIDANCE) + len(guidance.SKILL_SCRIPTS_GUIDANCE) <= 900


def _spec(**mcp):
    return AgentSpec.model_validate({
        "spec_version": 1, "name": "guided", "version": "1.0.0", "profile": "act",
        "models": {"main": {"model": "test:offline", "max_output_tokens": 1000}},
        "instructions": "Answer.", "budget": {"currency": "USD", "per_run": "0.5"}, "mcp": mcp})


def test_the_mcp_block_is_added_exactly_when_the_spec_has_a_server():
    from agentogami.kernel.compose.mcp import MCP_GUIDANCE, mcp_guidance
    assert mcp_guidance(_spec()) == ()
    assert mcp_guidance(_spec(crm={"allow": {}})) == (MCP_GUIDANCE,)
    assert MCP_GUIDANCE.startswith("# Connected systems\n")
    assert "mcp__" in MCP_GUIDANCE and "approval" in MCP_GUIDANCE and "outside data" in MCP_GUIDANCE
