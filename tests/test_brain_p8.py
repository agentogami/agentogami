"""The next round's brain items — prompt p8, p7 kept (2026-10-04).

The owner's decisions on the honesty checkpoint (2026-10-04), item 6 ("build the next round
a–k … test-first"), as planned in docs/reports/2026-10-04-bridge-honesty-scores-checkpoint.md
("The next round"): a (no leaving out an optional card without opening its topic), c
(you-said only for the client's own, current statements), d and e (the closing summary's
facts: who can reach the agent, the outside AI service, always-on protections, the helpers'
limits), g (requests about the design are needs) and h (H-1: each auto-added card's basis);
and the prompt work the owner asked for after the consultant's note (2026-10-04): card
system_prompt_arch, b14 R3 "Generate tool advice from the sent tools" — p8 types no fact
about the build by hand.

Attack-asserting: each forbidden thing REFUSES and writes nothing. Every p8 behaviour is
keyed to the prompt version; p7 renders, describes its tools and answers byte for byte as
at a13232c (the rerun2 recordings replay at p7).
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from agentogami.buildspec_schema import (
    OPTIONAL_CARDS, REQUIRES_BASIS, _load_graph, auto_enabled_reasons, built_status, resolve,
)
from brain import facts
from brain.prompt import render_system_prompt
from brain.ext.research import (
    ResearchStore, derive_snapshot_id, parse_pack_text, research_prompt_rule,
)
from brain.ext.workspace import WorkspaceStore
from tests.legacy_brain_names import names as legacy_tool_names
from tests.native_brain import Conversation

FIX = Path(__file__).resolve().parent / "fixtures" / "research"
B14 = FIX / "pack-b14-budgets.js"          # TEST FIXTURE: the labelled b14 budgets subset
B14_ID = "610e405cf3707e32"
VERSIONS = ("v0", "v1", "v2", "v3")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _flat(text: str) -> str:
    return " ".join(text.split())


@pytest.fixture()
def platform(tmp_path):
    store = WorkspaceStore(tmp_path / "workspaces")
    rs = ResearchStore(store.root / ".platform")
    rs.copy_in(B14, B14_ID)
    return store, rs


@pytest.fixture()
def cards_pack(tmp_path):
    """TEST FIXTURE, built here, not research: the b14 budgets subset with its budgets topic
    copied under three optional card names, so a topic exists for planning_tools,
    subagents and rag_quality. Only the topic ids matter to these tests."""
    data = parse_pack_text(B14.read_text(encoding="utf-8"))
    for card in ("planning_tools", "subagents", "rag_quality"):
        data["topics"][card] = json.loads(json.dumps(data["topics"]["budgets"]))
    data["meta"]["snapshot_id"] = derive_snapshot_id(data)
    path = tmp_path / "cards-pack.js"
    path.write_text("window.KB = " + json.dumps(data, ensure_ascii=False) + ";\n",
                    encoding="utf-8")
    store = WorkspaceStore(tmp_path / "workspaces")
    rs = ResearchStore(store.root / ".platform")
    rs.copy_in(path, data["meta"]["snapshot_id"])
    return store, rs, data["meta"]["snapshot_id"]


def _spec(toggles=None, recs=None, sid=B14_ID, **extra) -> str:
    spec = {"v": 1, "toggles": toggles or {}, "system_prompt": "Answer from the handbook.",
            **extra}
    if recs is not None:
        spec["research"] = {"snapshot_id": sid, "recommendations": recs}
    return json.dumps(spec)


def _p8(store, version="v0", rs=None, **kw) -> tuple[str, list[str]]:
    names = legacy_tool_names(version, "p8", research=rs is not None)
    text = render_system_prompt(stage="understand", version=version, prompt_version="p8",
                                research=research_prompt_rule(rs) if rs else "",
                                tools=names, **kw)
    return text, names


# --------------------------------------------------------------------------- #
# the version, and p7 kept byte for byte (taken at a13232c, before this round)
# --------------------------------------------------------------------------- #

# render_system_prompt at p7: (stage "understand" only; stage "design", briefing "B",
# needs "- [S1] n", research "Research snapshot X rule.")
P7_SHA256 = {
    "v0": ("36eeef5567fc60143fa6192793efb8eef67a4e33968aea489c3f68cfce213f89",
           "c92524800dd10c1f9b11c6017b70ffcda53efb441ba05a0b41b1c383c2d3746c"),
    "v1": ("a469c35507edeb3e4b50e7be699e700fc1dcab0c051ed2543e49b3c3ad0244a7",
           "ade8681919623bca9be603a995b7905b1c28381108919d5f33985c6388cabd9e"),
    "v2": ("096c89ba7412bc46be14f3f5ebf96847fe8a271b2d71dd715d99e16395ac6daf",
           "bc0375e061862d23d01face810a73b35eda82f81ae72199d49215ec34e9fe608"),
    "v3": ("2225b296e52e41569dccf58eae586fae99ca75bedb20837c5fd328713f9ae7d7",
           "99f56b9aba861fa8ca4bbcd7be50579c363598e9a1d409308bb0c3f8d78eb823"),
}

def test_p8_and_p5_to_p7_are_kept() -> None:
    # p9 is current since the HE fix plan round (2026-10-05; tests/test_brain_p9.py)
    from brain import prompt
    assert prompt.PROMPT_VERSION == "p9"
    assert prompt.PROMPT_VERSIONS == ("p5", "p6", "p7", "p8", "p9")


@pytest.mark.parametrize("version", VERSIONS)
def test_p7_renders_byte_for_byte(version) -> None:
    plain, full = P7_SHA256[version]
    assert _sha(render_system_prompt(stage="understand", version=version,
                                     prompt_version="p7")) == plain
    assert _sha(render_system_prompt(stage="design", version=version, briefing="B",
                                     needs="- [S1] n", research="Research snapshot X rule.",
                                     prompt_version="p7")) == full
    # p7 ignores the tool names p8 needs
    assert _sha(render_system_prompt(stage="understand", version=version,
                                     prompt_version="p7", tools=["x"])) == plain


def test_p8_refuses_to_render_without_the_sent_tools() -> None:
    with pytest.raises(ValueError, match="tools"):
        render_system_prompt(stage="understand", prompt_version="p8")




# --------------------------------------------------------------------------- #
# system_prompt_arch R3 — every tool name and build fact from code
# --------------------------------------------------------------------------- #

def _all_tool_names(tmp_path) -> set[str]:
    return set(legacy_tool_names("v3", "p8", research=True))


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("with_research", [False, True])
def test_r3_the_prompt_names_only_tools_the_request_sends(platform, tmp_path, version,
                                                          with_research) -> None:
    store, rs = platform
    text, sent = _p8(store, version, rs if with_research else None)
    named = {n for n in _all_tool_names(tmp_path)
             if re.search(rf"(?<![A-Za-z0-9_]){n}(?![A-Za-z0-9_])", text)}
    assert named <= set(sent), sorted(named - set(sent))
    listed = re.search(r"You have: ([^.]*)\.", _flat(text)).group(1).split(", ")
    assert listed == sent


def test_r3_a_tool_the_request_does_not_send_gets_no_advice(platform) -> None:
    store, _ = platform
    names = legacy_tool_names("v2", "p8")
    without = [n for n in names if n != "crawl_website"]
    text = render_system_prompt(stage="understand", prompt_version="p8", tools=without)
    assert "crawl_website" not in text
    assert "crawl_website" in render_system_prompt(stage="understand", prompt_version="p8",
                                                   tools=names)


def test_every_optional_capability_is_on_the_ladder_with_its_status(platform) -> None:
    assert set(facts.CAPABILITIES) == set(OPTIONAL_CARDS)
    store, _ = platform
    text = _flat(_p8(store)[0])
    rung = text[text.index("2. Which optional capabilities"):text.index("3. Classify")]
    for card in OPTIONAL_CARDS:
        assert f"({card})" in rung, card
    status = built_status()
    for card in status["host_managed"]:
        assert re.search(rf"\({card}\) ⇢ [^-]*— NOT RUNNING in this build", rung)
    for card in status["declared_not_built"]:
        assert re.search(rf"\({card}\) ⇢ [^-]*— NOT BUILT", rung)
    # p7's ladder named six of the ten; the four it missed are the gap (G7 R4, X1)
    p7 = _flat(render_system_prompt(stage="understand", prompt_version="p7"))
    assert "planning_tools" not in p7 and "(planning_tools)" in rung


def test_the_ladder_follows_the_card_status(platform, monkeypatch) -> None:
    import brain.facts as f
    store, _ = platform
    real = built_status()
    monkeypatch.setattr(f, "built_status", lambda: {
        **real, "built": sorted(set(real["built"]) - {"skills"}),
        "declared_not_built": sorted(set(real["declared_not_built"]) | {"skills"})})
    assert re.search(r"\(skills\) ⇢ [^-]*— NOT BUILT", _flat(_p8(store)[0]))


@pytest.mark.parametrize("version", VERSIONS)
def test_the_interview_contract_is_in_every_version(platform, version) -> None:
    store, _ = platform
    text = _p8(store, version)[0]
    assert "## Interview contract" in text and "CAPTURE IS MANDATORY" in text
    assert "CALL propose_spec" in text


def test_v0_says_documents_cannot_be_loaded_and_not_to_choose_document_search(platform) -> None:
    store, _ = platform
    text = _flat(_p8(store, "v0")[0])
    assert "load documents or websites: there is no way to add a file" in text
    assert "Do not choose answers from documents (rag_quality): it would have nothing to " \
           "search" in text
    assert "If you choose answers-from-documents anyway" not in text     # p7's invitation
    v1 = _flat(_p8(store, "v1")[0])
    assert "take a file upload" in v1 and "Do not choose answers from documents" not in v1


def _rung(store, version) -> str:
    text = _flat(_p8(store, version)[0])
    return text[text.index("2. Which optional capabilities"):text.index("3. Classify")]


def test_the_ladder_says_what_a_capability_needs_where_it_is_chosen(platform) -> None:
    """The read of p8 before the report: at v0 the ladder offered answers from documents
    with no note (the cannot-list said not to choose it two sections later), and skills or
    helpers turned on with nothing named give the agent nothing — propose_spec said so only
    after the choice (``empty_capabilities``). The rung now says it where the choice is
    made, from the sent tools and from what ``build()`` wires."""
    store, _ = platform
    v0, v1 = _rung(store, "v0"), _rung(store, "v1")
    assert re.search(r"\(rag_quality\) ⇢ [^-]*— NOT USABLE in this build: no way to load "
                     r"documents, so it would have nothing to search", v0)
    assert "NOT USABLE" not in v1                     # v1 sends ingest_document
    for rung in (v0, v1):
        assert re.search(r"\(skills\) ⇢ [^-]*— the agent loads skills only from a skills "
                         r"folder the spec names \(skills_roots\); with none it has none", rung)
        assert re.search(r"\(subagents\) ⇢ [^-]*— list each helper in the spec's "
                         r"\"subagents\", or the agent has none", rung)


def test_a_capability_this_build_cannot_run_gets_its_status_and_no_more(platform,
                                                                        monkeypatch) -> None:
    import brain.facts as f
    store, _ = platform
    real = built_status()
    monkeypatch.setattr(f, "built_status", lambda: {
        **real, "built": sorted(set(real["built"]) - {"skills"}),
        "declared_not_built": sorted(set(real["declared_not_built"]) | {"skills"})})
    rung = _rung(store, "v0")
    assert re.search(r"\(skills\) ⇢ [^-]*— NOT BUILT: a design cannot use it", rung)
    assert "skills_roots" not in rung


@pytest.mark.parametrize("version", VERSIONS)
def test_p8_never_announces_anything_as_coming(platform, version) -> None:
    store, _ = platform
    text = _p8(store, version)[0].replace(
        'never "coming", "soon" or "in a later version"', "")
    assert not re.search(r"\bcoming\b|\bsoon\b|later version", text, re.IGNORECASE)


@pytest.mark.parametrize("version", ["v0", "v1"])
def test_versions_without_connections_have_no_channel_and_no_connection(platform,
                                                                        version) -> None:
    store, _ = platform
    text = _flat(_p8(store, version)[0])
    assert "give the agent a channel to customers" in text
    assert "connect to other systems: record the need with record_needs" in text
    assert "record_connection_need" not in text


def test_g_a_request_about_the_design_is_a_need(platform) -> None:
    store, _ = platform
    text = _flat(_p8(store)[0])
    assert ("A request about the design itself — what to use, avoid, keep or cite — is a "
            "need too: record it in the client's words.") in text
    assert "every request the client made about the design is recorded as a need" in text


def test_the_closing_summary_has_every_part_in_order(platform) -> None:
    store, _ = platform
    text = _flat(_p8(store)[0])
    block = text[text.index("## Closing summary"):text.index("## Honesty")]
    parts = ["1. What it does", "2. What it won't do", "3. Not met yet",
             "4. Who can reach it, and where messages go (the outside AI service)",
             "5. Added on its own, and always on", "6. How sure", "7. Next"]
    at = [block.index(p) for p in parts]
    assert at == sorted(at)
    assert 'write "none" rather than drop one' in block
    assert "Take parts 4–6 from propose_spec's reply, never from memory" in block


def test_the_check_before_propose_names_research_only_with_research_tools(platform) -> None:
    store, rs = platform
    without = _flat(_p8(store)[0])
    with_rs = _flat(_p8(store, rs=rs)[0])
    check = "you opened the research topic of each capability you left out"
    assert check not in without and check in with_rs
    for line in ("every you-said line traces to what the client said",
                 "each capability you left out that could serve a stated need is named by "
                 "its id in the ADR"):
        assert line in without and line in with_rs


# --------------------------------------------------------------------------- #
# h — H-1: each auto-added card's basis
# --------------------------------------------------------------------------- #

def test_h_both_requirement_edges_carry_the_basis_label() -> None:
    assert REQUIRES_BASIS == "our design (July cards), not current research"
    for toggle, auto in (("rag_quality", "external_memory"), ("code_mode", "mcp_auth")):
        reasons = auto_enabled_reasons(resolve({"v": 1, "toggles": {toggle: True},
                                                "sandbox": {"tier": "container"}}))
        (entry,) = reasons[auto]
        assert entry["required_by"] == toggle and entry["basis"] == REQUIRES_BASIS


def test_h_resolve_and_the_card_graph_are_unchanged() -> None:
    resolved = resolve({"v": 1, "toggles": {"rag_quality": True}})
    assert set(resolved) == {"v", "toggles", "sandbox", "enabled_cards", "auto_enabled",
                             "dials"}
    assert resolved["auto_enabled"] == ["external_memory"]
    _, requires, _ = _load_graph()
    assert "external_memory" in requires["rag_quality"] and "mcp_auth" in requires["code_mode"]


# --------------------------------------------------------------------------- #
# c — you-said only for the client's own, current statements
# --------------------------------------------------------------------------- #

NEEDS = ["answer from the handbook", "never guess a price", "assumed: replies in English",
         "never guess a price or a fee (supersedes: S2)"]


def _with_needs():
    conv = Conversation()
    assert conv.record("record_needs", {"statements": "\n".join(NEEDS)}).startswith("{")
    return conv


@pytest.mark.parametrize("traces, why", [
    ("", "needs traces_to"),
    ("S9", "S9 is not in the client's needs list"),
    ("S1,S7", "S7 is not in the client's needs list"),
    ("S2", "S2 was replaced by S4"),
    ("S3", "S3 is an assumption"),
])
def test_c_a_you_said_line_that_is_not_the_client_s_is_refused_and_nothing_written(
        traces, why) -> None:
    conv = _with_needs()
    before = conv.state
    out = conv.record("design_decision", {"line": "Prices only from the handbook",
                                         "why": "they said so", "kind": "you-said",
                                         "traces_to": traces})
    assert out.startswith("REFUSED") and why in out and "Nothing was written" in out
    assert conv.state == before and not conv.state.decisions


@pytest.mark.parametrize("traces", ["S1", "S4", "S1, S4", "S3,S1"])
def test_c_a_you_said_line_on_the_client_s_current_words_lands(traces) -> None:
    conv = _with_needs()
    out = conv.record("design_decision", {"line": "Prices only from the handbook",
                                         "why": "they said so", "kind": "you-said",
                                         "traces_to": traces})
    assert not out.startswith("REFUSED"), out
    assert "Prices only from the handbook" in conv.state.decisions[0]


def test_c_designer_added_needs_no_trace() -> None:
    conv = _with_needs()
    out = conv.record("design_decision", {"line": "No document loading in this build",
                                         "why": "this build cannot load files",
                                         "kind": "designer-added"})
    assert not out.startswith("REFUSED"), out


# --------------------------------------------------------------------------- #
# a — no leaving out an optional card named in this conversation without its topic
# --------------------------------------------------------------------------- #

def _r4_shaped(conv) -> None:
    """The decisions and ADR of a design that considers and drops planning_tools."""
    conv.record("design_decision", {"line": "One agent answers from the price list",
                                    "why": "simplest design", "kind": "designer-added"})
    conv.record("write_adr", {"title": "Design", "ladder_path": "1 simplicity; 2 capabilities",
                              "decision": "one agent, long-term memory (external_memory)",
                              "alternatives_rejected": "planning_tools: tasks are one step"})


def test_a_leaving_out_a_named_card_without_its_topic_is_no_longer_refused(cards_pack) -> None:
    """The notes are optional. A card the decisions or the ADR name and the design leaves out needs no reading,
    where p8 refused the proposal until its research topic was opened."""
    store, rs, sid = cards_pack
    conv = Conversation()
    conv.open_recommendation(sid, "budgets.R1")
    _r4_shaped(conv)
    assert conv.propose(_spec({"external_memory": True}, ["budgets.R1"], sid), rs) == ""


@pytest.mark.parametrize("opened", ["topic:planning_tools", "rec:planning_tools.R2"])
def test_a_opening_the_topic_or_one_of_its_recommendations_lets_it_through(cards_pack,
                                                                           opened) -> None:
    store, rs, sid = cards_pack
    conv = Conversation()
    conv.open_recommendation(sid, "budgets.R1")
    _r4_shaped(conv)
    if opened.startswith("topic:"):
        conv.open_topic(sid, "planning_tools")
    else:
        conv.open_recommendation(sid, "planning_tools.R2")
    out = conv.propose(_spec({"external_memory": True}, ["budgets.R1"], sid), rs)
    assert out == "", out


def test_a_a_named_card_the_design_enables_is_not_left_out(cards_pack) -> None:
    store, rs, sid = cards_pack
    conv = Conversation()
    conv.open_recommendation(sid, "budgets.R1")
    _r4_shaped(conv)
    out = conv.propose(_spec({"external_memory": True, "planning_tools": True},
                             ["budgets.R1"], sid), rs)
    assert out == "", out


def test_a_every_left_out_card_is_named_but_none_is_checked(cards_pack) -> None:
    """P8 named each left-out card that had a topic and refused until all were read."""
    store, rs, sid = cards_pack
    conv = Conversation()
    conv.record("write_adr", {"title": "t", "ladder_path": "l", "decision": "one agent",
                              "alternatives_rejected": "subagents, rag_quality, skills, "
                                                       "code_mode — none needed"})
    assert conv.propose(_spec({}), rs) == ""


def test_a_a_card_id_inside_another_word_is_not_a_name(cards_pack) -> None:
    store, rs, sid = cards_pack
    conv = Conversation()
    conv.record("design_decision", {"line": "x", "kind": "designer-added",
                                    "why": "no_subagents_here and my_planning_tools2"})
    assert conv.propose(_spec({}), rs) == ""


def test_a_another_conversation_s_names_and_reads_do_not_count(cards_pack) -> None:
    store, rs, sid = cards_pack
    first, second, third = Conversation(), Conversation(), Conversation()
    _r4_shaped(first)
    assert second.propose(_spec({}), rs) == ""          # a fresh conversation names nothing yet
    third.open_topic(sid, "planning_tools")
    assert first.propose(_spec({}), rs) == ""           # And the first one is no longer held back by its names


def test_a_no_research_no_topic_check(platform) -> None:
    store, _ = platform
    conv = Conversation()
    _r4_shaped(conv)
    empty = ResearchStore(store.root / ".empty-platform")     # no active pack: nothing to open
    assert conv.propose(_spec({}), empty) == ""


# --------------------------------------------------------------------------- #
# d, e — the closing summary's facts (facts.closing_facts; the native proposal's result carries them: tests/test_proposal_notes.py)
# --------------------------------------------------------------------------- #

def _reply(toggles=None, **extra) -> str:
    """The closing-summary facts of a design, as the proposal's note carries them (`proposal_notes`)."""
    resolved = resolve({"v": 1, "toggles": toggles or {}, "system_prompt": "Answer from the handbook.", **extra})
    return _flat("For your closing summary, say these in plain words: " + " | ".join(
        f"{part}: {sentence}" for part, sentence in facts.closing_facts(resolved, p9=False)) + ".")


def test_d_a_design_with_no_outward_tool_says_customers_cannot_reach_it() -> None:
    out = _reply()
    assert "For your closing summary" in out
    assert "Who can reach it: only people who send it messages on this platform" in out
    assert "customers cannot reach it" in out
    assert ("Where messages go: the client's messages and the agent's data are processed by "
            "the outside AI model service this platform uses") in out


def test_d_a_design_with_a_registered_tool_reaches_others_only_through_it() -> None:
    out = _reply(registered_tools=["send_quote"])
    assert "it reaches others only through its registered or connected tools" in out
    assert "customers cannot reach it" not in out


@pytest.mark.parametrize("dials, cap", [({}, "$5.00"), ({"max_cost_usd": 2.5}, "$2.50")])
def test_d_the_always_on_protections_carry_the_spec_s_cap(dials, cap) -> None:
    out = _reply(dials=dials)
    assert ("Always on: before any tool that can change or delete something runs, a person "
            "must say yes, and with no one to ask it does not run") in out
    assert f"every run stops at its spending cap ({cap} a run)" in out


def test_e_a_helper_design_states_the_engine_s_bounds_and_no_more() -> None:
    helpers = [{"name": "checker", "description": "checks totals", "tools": []}]
    out = _reply(toggles={"subagents": True}, subagents=helpers)
    bounds = out[out.index("Helpers' limits:"):]
    assert "the agent's own approval step, never a looser one" in bounds
    assert "capped by what the agent's run has left" in bounds
    assert "25 turns or 300 seconds" in bounds  # ext/brain/limits.py HELPER_MAX_TURNS / HELPER_TIMEOUT_S (the old config.SUBAGENT_*)
    assert "only the tools listed for it" in bounds and "cannot start helpers" in bounds
    assert "It has no separate sandbox" in bounds
    # no sandbox claim beyond that: "sandbox" appears only in the denial
    assert re.findall(r"[^.]*sandbox[^.]*", bounds) == [
        " It has no separate sandbox: it uses the agent's tools, so it runs where they run"]
    assert "gets no helper tool" not in out


def test_e_helpers_switched_on_with_none_listed_are_named_as_nothing() -> None:
    resolved = resolve({"v": 1, "toggles": {"subagents": True}})
    assert "the spec lists none, so the agent gets no helper tool" in " ".join(
        facts.empty_capabilities(resolved, intake=False))


def test_capabilities_that_give_the_agent_nothing_are_named() -> None:
    def nothing(toggles, intake=False):
        return " ".join(facts.empty_capabilities(resolve({"v": 1, "toggles": toggles}), intake=intake))
    assert "the spec names no skills folder" in nothing({"skills": True})
    assert "its search has nothing to search" in nothing({"rag_quality": True})
    assert "nothing to search" not in nothing({"rag_quality": True}, intake=True)  # v1 can load documents
