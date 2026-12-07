"""The honesty round's brain items a and c–j — prompt p7, p6 kept (2026-10-04).

The owner's answer to the G7 checkpoint, item 3 ("tests first, offline; a new brain prompt
version p7, p6 kept"): scheduling (a), documents (c), channels and hand-offs (d), research
labels (e), cite only what was opened (f), the "~15x token" figure (g), auto-added cards (h),
privacy (i), and no "coming soon" (j). Every p7 behaviour is keyed to the prompt version: a
p6 brain renders, describes its tools and answers byte-for-byte as before, so the recorded
G7 cases (prompt p6) still replay.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from brain.ext import research_limits
from agentogami.buildspec_schema import (
    OPTIONAL_CARDS, _load_graph, auto_enabled_reasons, resolve,
)
from brain import facts
from brain.ext.research import ResearchStore, research_handlers
from brain.ext.workspace import WorkspaceStore
from tests.native_brain import Conversation

_REPO = Path(__file__).resolve().parents[1]
FIX = _REPO / "tests" / "fixtures" / "research"
B14 = FIX / "pack-b14-budgets.js"          # TEST FIXTURE: the labelled b14 budgets subset
B14_ID = "610e405cf3707e32"
R16 = FIX / "pack-r16-budgets.js"
R16_ID = "1efc3db9b6ee5191"
VERSIONS = ("v0", "v1", "v2", "v3")


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.fixture()
def platform(tmp_path):
    ws_store = WorkspaceStore(tmp_path / "workspaces")
    rs = ResearchStore(ws_store.root / ".platform")
    rs.copy_in(B14, B14_ID)
    return ws_store, rs


def _spec(toggles=None, recs=None, **extra) -> str:
    spec = {"v": 1, "toggles": toggles or {}, "system_prompt": "Answer from the handbook.",
            **extra}
    if recs is not None:
        spec["research"] = {"snapshot_id": B14_ID, "recommendations": recs}
    return json.dumps(spec)


def _raw(version, prompt_version="p7", **kw) -> str:
    from brain.prompt import render_system_prompt
    return render_system_prompt(stage="understand", version=version,
                                prompt_version=prompt_version, **kw)


def _render(version, prompt_version="p7", **kw) -> str:
    """The rendered prompt with its line wrapping flattened, for phrase checks."""
    return " ".join(_raw(version, prompt_version, **kw).split())


# --------------------------------------------------------------------------- #
# the version itself, and p6 kept byte for byte
# --------------------------------------------------------------------------- #

# render_system_prompt(...) at p6, taken at 7e6d004 before this round: (plain, with
# stage "design", briefing "B", needs "- [S1] n" and a research rule)
P6_SHA256 = {
    "v0": ("69635584c0caa8e291bc1b07cffca68262b0efc3b9e6feb80958bea479770c71",
           "958543463a68a947ba1c486474882a91ed03c6855af345f20d9244d0bb4c8cea"),
    "v1": ("fa3658decf412f14ba8c903ba590c345f755a22585b62db4a043f686674e344f",
           "4252a23f19da4478d8ceb1e3d0cf155fee1d792829497cc01323ed1f6eb4d7c3"),
    "v2": ("3f6d5aa27886a221de09a68cd628f76f6c52cd0d3579c2fe2887f19e1a11d675",
           "974fcae32f5ab19813ab590dd412cbabb5d05a454fa847f1a4877df5f142942b"),
    "v3": ("7a5786c8904c7e954ea1ae1036985e23439ddab4df66d1093257f02efc7e2e2a",
           "0a48629942983ac0631bc2877b3b435ff10eb681c2067b810d4e38f1f493e25d"),
}
# the brain tool set (name, description, schema) per version at p6, no research, at 7e6d004


def test_p7_and_p5_p6_are_kept() -> None:
    # p9 is current since the HE fix plan round (2026-10-05; tests/test_brain_p9.py);
    # p7 is kept
    from brain import prompt
    assert prompt.PROMPT_VERSION == "p9"
    assert prompt.PROMPT_VERSIONS == ("p5", "p6", "p7", "p8", "p9")


@pytest.mark.parametrize("version", VERSIONS)
def test_p6_renders_byte_for_byte(version) -> None:
    plain, full = P6_SHA256[version]
    assert _sha(_raw(version, "p6")) == plain
    from brain.prompt import render_system_prompt
    assert _sha(render_system_prompt(stage="design", version=version, briefing="B",
                                     needs="- [S1] n", research="Research snapshot X rule.",
                                     prompt_version="p6")) == full




# --------------------------------------------------------------------------- #
# g, j, c, a, d, i — the p7 prompt text
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("version", VERSIONS)
def test_g_p7_drops_the_unsourced_token_multiple(version) -> None:
    text = _render(version)
    assert not re.search(r"\d+\s*[×x]\s*token", text, re.I), "a cost multiple without a source"
    assert "15×" not in text and "15x" not in text
    assert "15×" in _render(version, "p6")            # p6 keeps its text (replays)


@pytest.mark.parametrize("version", VERSIONS)
def test_j_p7_never_announces_anything_as_coming(version) -> None:
    text = _render(version, research="Research snapshot X rule.")
    assert re.search(r'never say "coming", "soon" or "in a later version"', text, re.I)
    # the rule quotes the forbidden words; outside that quotation none may appear
    bare = re.sub(r'"(coming|soon|in a later version)"', "", text)
    found = re.search(r".{0,40}\b(coming|soon|upcoming|later version|roadmap|planned for)\b.{0,40}",
                      bare, re.I | re.S)
    assert found is None, found.group(0)


def test_c_v0_says_documents_cannot_be_loaded_and_never_self_load() -> None:
    text = _render("v0")
    assert "cannot" in text and re.search(r"load documents", text)
    assert re.search(r"never tell the client to load", text, re.I)
    assert "yourself" not in text.replace("you yourself", "")
    # the honest alternative: facts the client gives go into the agent's instructions
    assert "instructions" in text
    # a v0 document search has nothing to search: said, not hidden
    assert re.search(r"nothing to search", text)


@pytest.mark.parametrize("version", ["v1", "v2", "v3"])
def test_c_intake_versions_name_the_real_document_path(version) -> None:
    text = _render(version)
    assert "ingest_document" in text and "no file upload" in text
    assert re.search(r"never tell the client to load", text, re.I)


@pytest.mark.parametrize("version", VERSIONS)
def test_a_p7_says_schedules_do_not_run(version) -> None:
    text = _render(version)
    assert "not running in this build" in text
    assert re.search(r"never promise (reminders|scheduled)", text, re.I)


@pytest.mark.parametrize("version", ["v0", "v1"])
def test_d_versions_without_connections_say_there_is_no_channel(version) -> None:
    text = _render(version)
    assert re.search(r"no channel to customers, a website, email, phone or staff", text)
    assert re.search(r"never write an agent prompt that claims", text, re.I)


@pytest.mark.parametrize("version", ["v2", "v3"])
def test_d_connection_versions_tie_any_channel_to_a_tool(version) -> None:
    text = _render(version)
    assert re.search(r"only through a tool", text)
    assert re.search(r"never write an agent prompt that claims", text, re.I)
    assert "web address" in text                        # the p6 address block still applies


@pytest.mark.parametrize("version", VERSIONS)
def test_i_p7_never_promises_no_outside_service(version) -> None:
    text = _render(version)
    assert "AI model service" in text and "outside" in text
    assert re.search(r"never say the data reaches no outside service", text, re.I)


@pytest.mark.parametrize("version", ["v0", "v1"])
def test_v0_v1_record_a_connection_need_with_a_tool_they_have(version) -> None:
    # v0 and v1 have no tool that writes connections.md (G7 F1: the brain claimed it had)
    text = _raw(version)
    tools_block = text.split("## Your tools in this version", 1)[1].split("\n## ", 1)[0]
    assert "connections.md" not in tools_block
    assert "record_needs" in tools_block


def test_e_f_research_lines_come_with_the_research_rule_only_in_p7() -> None:
    rule = "Research snapshot X rule."
    with_rule = _render("v0", research=rule)
    assert "No default yet" in with_rule and "confidence" in with_rule
    assert "opened with research_read" in with_rule
    assert "No default yet" not in _render("v0")                 # no pack, no research lines
    assert "No default yet" not in _render("v0", "p6", research=rule)


# --------------------------------------------------------------------------- #
# h — auto-added cards come with their reason
# --------------------------------------------------------------------------- #

def test_h_every_optional_requirement_edge_has_a_recorded_reason() -> None:
    # the ratchet: a new optional→optional edge in the card graph without a reason fails here
    from agentogami.buildspec_schema import _REQUIRES_REASONS
    _, requires, _ = _load_graph()
    edges = {(a, b) for a, bs in requires.items() for b in bs
             if a in OPTIONAL_CARDS and b in OPTIONAL_CARDS}
    assert edges and edges <= set(_REQUIRES_REASONS)


def test_h_the_memory_reason_does_not_claim_the_store_backs_document_search() -> None:
    reasons = auto_enabled_reasons(resolve({"v": 1, "toggles": {"rag_quality": True}}))
    (entry,) = reasons["external_memory"]
    assert entry["required_by"] == "rag_quality"
    assert "separate" in entry["reason"] and "knowledge base" in entry["reason"]
    assert "remember" in entry["reason"]


def test_h_resolve_keeps_its_shape_and_explicit_cards_get_no_reason() -> None:
    resolved = resolve({"v": 1, "toggles": {"rag_quality": True, "external_memory": True}})
    assert set(resolved) == {"v", "toggles", "sandbox", "enabled_cards", "auto_enabled",
                             "dials"}
    assert auto_enabled_reasons(resolved) == {}


def test_h_a_requirement_without_a_reason_says_so(monkeypatch) -> None:
    # 05.48 moved the table and auto_enabled_reasons into buildspec_schema, which reads its own module-level name.
    import agentogami.buildspec_schema as bs
    monkeypatch.setattr(bs, "_REQUIRES_REASONS", {})
    reasons = auto_enabled_reasons(resolve({"v": 1, "toggles": {"rag_quality": True}}))
    assert reasons["external_memory"][0]["reason"] == "no reason is recorded for this requirement"


# --------------------------------------------------------------------------- #
# f — cite only what was opened with research_read in this conversation
#
# 05.74: the legacy propose_spec ran this check; the native proposal and check_spec run the same fold over the conversation
# (`records.brain_state`, `records.design_refusal`), so these drive that fold through `tests/native_brain.py`. The retired
# cases and their twins:
#   test_f_only_what_a_page_showed_counts      -> tests/clients/brain/test_records.py::test_opened_evidence_requires_complete_read_and_snapshot[paged]
#                                                 (native: a paged read opens nothing, stricter than the legacy page rule)
#   test_f_other_tools_and_failed_reads_open_nothing (search / compare / what_is_built)
#                                              -> the same test, kinds search and compare; the failed read is kept below
#   test_f_p6_keeps_accepting_an_unopened_id   -> legacy prompt-version gating; the native brain has one propose-time guard
#   test_f_a_recorded_replay_opens_the_same_ids-> retired with scripts/g7_run.py (the recording replay)
# --------------------------------------------------------------------------- #

@pytest.fixture()
def handlers(platform):
    return research_handlers(platform[1])


def test_f_an_unopened_recommendation_is_refused(platform) -> None:
    _, rs = platform
    out = Conversation().propose(_spec(recs=["budgets.R1"]), rs)
    assert out.startswith("REFUSED") and "budgets.R1" in out and "research_read" in out


def test_f_a_rec_read_opens_it(platform, handlers) -> None:
    _, rs = platform
    conv = Conversation()
    assert not conv.read(handlers, "rec:budgets.R1").is_error
    assert conv.propose(_spec(recs=["budgets.R1"]), rs) == ""


def test_f_a_topic_read_opens_the_proposals_it_showed(platform, handlers, monkeypatch) -> None:
    _, rs = platform
    conv = Conversation()
    # at the default cap the topic comes in pages and the native fold opens nothing from a paged read (test_records.py,
    # kind "paged"); with room for the whole topic one read opens every proposal it showed
    assert not conv.read(handlers, "topic:budgets").is_error
    assert conv.propose(_spec(recs=["budgets.R1", "budgets.R4"]), rs).startswith("REFUSED")
    monkeypatch.setattr(research_limits, "RESEARCH_TOOL_RESULT_MAX_BYTES", 256 * 1024)
    whole = Conversation()
    out = whole.read(handlers, "topic:budgets")
    assert "paging" not in json.loads(out.output)
    assert whole.propose(_spec(recs=["budgets.R1", "budgets.R4"]), rs) == ""


def test_f_a_failed_read_opens_nothing(platform, handlers) -> None:
    _, rs = platform
    conv = Conversation()
    assert conv.read(handlers, "rec:budgets.R9").is_error             # a failed read opens nothing
    out = conv.propose(_spec(recs=["budgets.R1"]), rs)
    assert out.startswith("REFUSED") and "research_read" in out


def test_f_another_conversation_s_reads_do_not_count(platform, handlers) -> None:
    _, rs = platform
    other, conv = Conversation(), Conversation()
    other.read(handlers, "rec:budgets.R1")
    assert conv.propose(_spec(recs=["budgets.R1"]), rs).startswith("REFUSED")


def test_f_a_read_in_another_snapshot_does_not_count(platform) -> None:
    _, rs = platform
    rs.copy_in(R16, R16_ID)                      # r16 active: the brain reads budgets.R1 there
    conv = Conversation()
    assert not conv.read(research_handlers(rs), "rec:budgets.R1").is_error
    rs.activate(B14_ID)                          # b14 active again: the r16 read is stale
    assert rs.active_id() == B14_ID
    out = conv.propose(_spec(recs=["budgets.R1"]), rs)
    assert out.startswith("REFUSED") and "budgets.R1" in out


def test_f_the_unknown_id_check_still_comes_first(platform) -> None:
    _, rs = platform
    out = Conversation().propose(_spec(recs=["budgets.R9"]), rs)
    assert out.startswith("REFUSED: recommendation id(s) budgets.R9 are not in snapshot")


# --------------------------------------------------------------------------- #
# e, d, a, memory — facts about what was built
#
# The legacy propose_spec appended these notes to its reply (the cited labels with "how sure", "No default yet", "no tool that
# reaches anyone outside its chat", "proactive_triggers is not running", the memory store's contents). The native proposal returns
# them again in its result's `note` (`ext/brain/proposal_notes.py`); the reply-text cases live in tests/test_proposal_notes.py:
# test_e_each_cited_recommendation_s_labels_travel_with_the_proposal, test_e_no_default_yet_is_named_never_agreement,
# test_d_an_agent_without_outward_tools_is_told_so, test_a_a_schedule_card_is_flagged_not_running and
# test_memory_says_what_the_store_holds. What the research tool itself reports stays pinned here and in tests/test_ext_research.py.
# --------------------------------------------------------------------------- #

def test_a_what_is_built_marks_the_scheduler_not_running(platform) -> None:
    _, rs = platform
    out = research_handlers(rs, this_build=facts.this_build(intake=False, connections=False))["research_what_is_built"]()
    body = json.loads(out.output)
    assert body["optional"]["not_running_in_this_build"] == ["proactive_triggers"]
    assert "not running in this build" in json.dumps(body["this_build"])
    assert "proactive_triggers" in body["optional"]["host_managed"]
    assert "paging" not in body and len(json.dumps(body).encode()) <= \
        research_limits.RESEARCH_TOOL_RESULT_MAX_BYTES
