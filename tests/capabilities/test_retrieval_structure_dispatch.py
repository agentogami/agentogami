"""R5 (design 5/I3, 10.1; STUDY-2026-11 5): the structure tools through the real dispatch path.

The Composer builds the retrieval capability for a spec, the engine runs a scripted model that calls each new tool, and dispatch
authorizes, runs, measures and records them. Proves what the unit tests only simulate: the new names and versions pass the ceiling
and the guard, each call's result is the untrusted data block, and each tool's citations are committed against ITS OWN call.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from xml.etree import ElementTree as ET

import httpx
import pytest
from pydantic_ai.messages import ModelRequest, ToolReturnPart
from pydantic_ai.usage import UsageLimits

from agentogami.testing.census import Text

_TESTS = Path(__file__).resolve().parents[1]
for _folder in ("budget", "compose", "runtime", "capabilities"):
    sys.path.insert(0, str(_TESTS / ("capabilities" if _folder == "capabilities" else f"kernel/{_folder}")))

from compose_harness import ToolCallCensus, ToolUse, run_deps  # noqa: E402
from test_retrieval_rendering import (  # noqa: E402,F401
    Composer, EXAMPLE, DEV_YAML, FilesystemArtifactStore, Ports, RecordingEmit, SqlUnitOfWorkFactory, ModuleType, artifact_names,
    citation_db, citation_spec, dev_secrets, fixed_ceiling, load_deploy, make_budget, make_runtime,
)
from test_retrieval_structure_tools import Library, card, mention  # noqa: E402
from test_retrieval_reading_tools import pages_read, persian_pages, pieces_of  # noqa: E402

from agentogami.capabilities.knowledge.ingest import structured_document  # noqa: E402
from agentogami.capabilities.retrieval.structure import AroundRead, SectionRead, SectionRef, ref_of  # noqa: E402

pytestmark = pytest.mark.postgres

NAMES = ["search_knowledge", "fetch_passage", "list_knowledge", "get_outline", "find_mentions", "read_section", "read_pages", "read_around"]


def tiered_spec(tier):
    """The citation probe's spec with the retrieval config R6 added: `tools` absent for tier None, else "basic" or "full"."""
    spec = citation_spec().model_dump(mode="json")
    spec["capabilities"] = {"retrieval": {"index": "manuals", **({} if tier is None else {"tools": tier})}}
    return type(citation_spec()).model_validate(spec)


def composer(engine, backend, monkeypatch, http, root, *, tier):
    from agentogami.capabilities.retrieval.descriptor import RetrievalDescriptor
    module = ModuleType("retrieval_structure_dispatch")
    module.descriptor = RetrievalDescriptor(retrievers={"manuals": backend})
    monkeypatch.setitem(sys.modules, module.__name__, module)
    units = SqlUnitOfWorkFactory(engine)
    return Composer(client_id="c1", deploy=load_deploy(DEV_YAML), units=units, budget=make_budget(RecordingEmit()),
                    secrets=dev_secrets(), ceiling=fixed_ceiling(NAMES), http_client=http, client_root=EXAMPLE,
                    catalog={"retrieval": f"{module.__name__}:descriptor"},
                    artifacts=FilesystemArtifactStore(root, client_id="c1", referenced=artifact_names(units, "c1")),
                    fence=make_runtime(engine, Ports()).fence)


def drive(citation_db, monkeypatch, tmp_path, backend, uses, *, tier="full"):
    wire = ToolCallCensus("anthropic", [*uses, Text("done")])
    run = citation_db.seed_run(tenant_id="a")

    async def go(engine):
        async with httpx.AsyncClient(transport=wire) as http:
            made = composer(engine, backend, monkeypatch, http, tmp_path, tier=tier)
            assembled = await made.assemble(await made.register(tiered_spec(tier)))
            return await assembled.engine.run("retrieve", deps=run_deps(run, assembled.ceiling, scopes=()),
                                              usage_limits=UsageLimits(count_tokens_before_request=False))
    result = citation_db.run(go)
    returns = [part for m in result.all_messages() if isinstance(m, ModelRequest)
               for part in m.parts if isinstance(part, ToolReturnPart)]
    citations = [(e["payload"]["tool"], e["payload"]["tool_call_id"], e["payload"]["source_id"])
                 for e in citation_db.events(run) if e["type"] == "citation.emitted"]
    types = [e["type"] for e in citation_db.events(run)]
    return returns, citations, types


def library():
    backend = Library({"a" * 12 + "0001": "Alpha report"})
    backend.cards = [card(1, "Alpha report")]
    backend.places = [mention(1), mention(2)]
    # R6: what the three reading methods answer, from a real structured document
    note = structured_document("Alpha report", ["# One\nsome facts about 2030\n"], kind="md")
    pieces, section = pieces_of(note, "Alpha report"), note.anatomy["sections"][0]
    ref = ref_of("a" * 12 + "0001")
    backend.section = SectionRead(ref=ref, name="Alpha report", section=SectionRef(section["id"], "", "One", "One", 1, 1, 1), pieces=pieces)
    backend.pages = pages_read(structured_document("Alpha report", persian_pages(count=3, lines=4), kind="pdf"), "Alpha report")
    backend.around = AroundRead(found=True, ref=ref, name="Alpha report", chars=note.anatomy["chars"], low=0, high=note.anatomy["chars"],
                                pieces=pieces)
    backend.section_id = section["id"]
    return backend


def test_each_new_tool_runs_through_dispatch_and_cites_against_its_own_call(citation_db, monkeypatch, tmp_path):
    backend = library()
    uses = [ToolUse("list_knowledge", {}), ToolUse("get_outline", {"source": "Alpha report"}),
            ToolUse("find_mentions", {"phrase": "آبیاری"}), ToolUse("search_knowledge", {"query": "q", "source": "Alpha report"}),
            ToolUse("read_section", {"source": "Alpha report", "section": backend.section_id}),
            ToolUse("read_pages", {"source": "Alpha report", "first": 1, "last": 2}),
            ToolUse("read_around", {"passage_id": "chunk-1"})]
    returns, citations, types = drive(citation_db, monkeypatch, tmp_path, backend, uses)
    assert [r.tool_name for r in returns] == ["list_knowledge", "get_outline", "find_mentions", "search_knowledge", "read_section",
                                              "read_pages", "read_around"]
    roots = [ET.fromstring(r.content).tag for r in returns]
    assert roots == ["knowledge_map", "outline", "mentions", "passages", "text", "text", "text"]
    by_call = {}
    for tool, call_id, source_id in citations:
        by_call.setdefault((tool, call_id), []).append(source_id)
    assert {tool: ids for (tool, _), ids in by_call.items()} == {
        "list_knowledge": ["first-1"], "get_outline": ["chunk-1"], "find_mentions": ["chunk-1"],      # one per source with a place
        "read_section": ["chunk-1"], "read_pages": ["chunk-1"], "read_around": ["chunk-1"]}, "each reading call cites one chunk"
    assert len({call_id for _, call_id, _ in citations}) == 6, "one call each: no citation against another call's id"
    assert [r.tool_call_id for r in returns if ET.fromstring(r.content).tag == "text"] == [
        call_id for (tool, call_id) in by_call if tool in ("read_section", "read_pages", "read_around")]
    assert "run.failed" not in types and "segment.failed" not in types


def test_a_foreign_source_through_dispatch_is_the_same_text_as_an_unknown_one(citation_db, monkeypatch, tmp_path):
    uses = [ToolUse("get_outline", {"source": "b" * 16}), ToolUse("get_outline", {"source": "c" * 16})]
    returns, citations, _ = drive(citation_db, monkeypatch, tmp_path, library(), uses)
    first, second = (r.content for r in returns)
    assert first.replace("b" * 16, "X") == second.replace("c" * 16, "X") and citations == []


def test_without_a_tier_the_model_is_given_only_todays_two_tools(citation_db, monkeypatch, tmp_path):
    returns, citations, types = drive(citation_db, monkeypatch, tmp_path, library(), [ToolUse("search_knowledge", {"query": "q"})],
                                      tier=None)
    root = ET.fromstring(returns[0].content)
    assert root.tag == "passages" and not list(root.iter("sources")), "tier None: search version 1, no <sources> block"


def system_text(citation_db, monkeypatch, tmp_path, backend, tier):
    """The system prompt of the first request the built agent sends, and its spec (compose gives layers 1, 2, 3 and the guidance)."""
    wire = ToolCallCensus("anthropic", [Text("done")])
    run = citation_db.seed_run(tenant_id="a")
    spec = tiered_spec(tier)

    async def go(engine):
        async with httpx.AsyncClient(transport=wire) as http:
            made = composer(engine, backend, monkeypatch, http, tmp_path, tier=tier)
            assembled = await made.assemble(await made.register(spec))
            await assembled.engine.run("retrieve", deps=run_deps(run, assembled.ceiling, scopes=()),
                                       usage_limits=UsageLimits(count_tokens_before_request=False))
    citation_db.run(go)
    system = json.loads(wire.requests[0].body)["system"]
    return "\n".join(block["text"] for block in system), spec


@pytest.mark.parametrize("tier", ["basic", "full"])
def test_the_knowledge_block_lands_at_layer_3_after_the_client_text_in_the_built_agents_prompt(citation_db, monkeypatch, tmp_path, tier):
    """R7a (STUDY-2026-11 6.4): compose places the retrieval capability's block after the client's instructions, in the stable
    prefix, and exactly once; it names the tools the agent is offered."""
    from agentogami.capabilities.guidance import knowledge_guidance
    from agentogami.kernel.context.layers import PLATFORM_INSTRUCTIONS, PROFILE_INSTRUCTIONS
    base, spec = system_text(citation_db, monkeypatch, tmp_path, library(), None)
    actual, _ = system_text(citation_db, monkeypatch, tmp_path, library(), tier)
    offered = {"basic": ["read_around"], "full": [n for n in NAMES if n not in ("search_knowledge", "fetch_passage")]}[tier]
    block = knowledge_guidance(offered)
    assert base.startswith("\n".join((PLATFORM_INSTRUCTIONS, PROFILE_INSTRUCTIONS[spec.profile], spec.instructions)))
    # compose's own additions after the client's text come first, then the capabilities' layer-3 blocks (composer.py, layer loop), then layer 4
    assert actual.rstrip() == (base + "\n" + block).rstrip(), "the block is added at layer 3 and nothing else in the prompt changes"
    assert actual.count("# Knowledge") == 1 and actual.index(spec.instructions) < actual.index("# Knowledge")
    assert ("list_knowledge" in actual) == (tier == "full") and ("find_mentions" in actual) == (tier == "full")


def test_a_spec_without_tools_has_no_knowledge_block_and_its_prompt_keeps_its_bytes(citation_db, monkeypatch, tmp_path):
    from agentogami.kernel.context.layers import PLATFORM_INSTRUCTIONS, PROFILE_INSTRUCTIONS
    actual, spec = system_text(citation_db, monkeypatch, tmp_path, library(), None)
    assert actual.startswith("\n".join((PLATFORM_INSTRUCTIONS, PROFILE_INSTRUCTIONS[spec.profile], spec.instructions)))
    assert "# Knowledge" not in actual and "list_knowledge" not in actual and "find_mentions" not in actual


def two_documents():
    """The uc06 live run's library shape: refs of 12 hex characters and the uploaded file names."""
    backend = Library({"d857cc5e759b": "leave-policy-v2.0-2026.md", "992436189f0f": "who-to-ask.md"})
    backend.passages = []
    return backend


def test_a_list_of_sources_that_dispatch_accepted_reaches_the_search(citation_db, monkeypatch, tmp_path):
    """uc06 live run 2026-11-21 (dev a506a680): every `search_knowledge` call with a LIST of sources failed (31 of 31) with
    "2 validation errors for SearchArgsV2 ... input_type=tuple": dispatch had validated the model's JSON list, then froze the
    prepared arguments (arrays become tuples), and the body re-validated them strictly, where a tuple is not a list. These are the
    exact arguments the draft (turn 4) and the built agent in its test cases (turn 15) sent."""
    backend = two_documents()
    uses = [ToolUse("search_knowledge", {"query": "part-time staff leave entitlement contract", "source": ["d857cc5e759b", "992436189f0f"]}),
            ToolUse("search_knowledge", {"query": "laptop broken IT helpdesk contact", "source": ["who-to-ask.md", "leave-policy-v2.0-2026.md"]})]
    returns, _, types = drive(citation_db, monkeypatch, tmp_path, backend, uses)
    assert [ET.fromstring(r.content).tag for r in returns] == ["passages", "passages"], [r.content[:300] for r in returns]
    assert [call[3] for call in backend.calls if call[0] == "search_in"] == [
        ["d857cc5e759b", "992436189f0f"], ["who-to-ask.md", "leave-policy-v2.0-2026.md"]]
    assert "run.failed" not in types


@pytest.mark.parametrize("value", [["a1b2c3d4e5f6"] * 6, [], [["d857cc5e759b"]], {"ref": "d857cc5e759b"}],
                         ids=["six", "empty", "nested", "object"])
def test_a_source_of_the_wrong_shape_is_still_refused_before_the_search_and_says_the_right_shape(citation_db, monkeypatch, tmp_path,
                                                                                                    value):
    """The attack: six sources, an empty list, a nested list and an object never reach the backend; the refusal names the shape in
    one sentence instead of one error per branch of the union."""
    from pydantic_ai.messages import RetryPromptPart
    backend = two_documents()
    wire = ToolCallCensus("anthropic", [ToolUse("search_knowledge", {"query": "q", "source": value}), Text("done")])
    run = citation_db.seed_run(tenant_id="a")

    async def go(engine):
        async with httpx.AsyncClient(transport=wire) as http:
            made = composer(engine, backend, monkeypatch, http, tmp_path, tier="full")
            assembled = await made.assemble(await made.register(tiered_spec("full")))
            return await assembled.engine.run("retrieve", deps=run_deps(run, assembled.ceiling, scopes=()),
                                              usage_limits=UsageLimits(count_tokens_before_request=False))
    result = citation_db.run(go)
    retry, = [part for m in result.all_messages() if isinstance(m, ModelRequest)
              for part in m.parts if isinstance(part, RetryPromptPart)]
    assert not [c for c in backend.calls if c[0] == "search_in"], "nothing was searched"
    messages = [entry["msg"] for entry in json.loads(retry.content)]
    assert messages == ["source is one ref or exact name from list_knowledge, or a list of 1 to 5 of them"], messages
