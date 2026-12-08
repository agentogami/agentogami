"""HE fix plan F8 (check-up agentogami-demo-2026-10-04; pack b14 `51999a6618cdbbb2`, topics
`subagents`, `mcp_auth`, `skills`, `code_mode`, `proactive_triggers`): optional cards
accepted with nothing behind them, and settings the design assistant wrote that only the
platform may set.

Found at HEAD (the reflection, F8): a helper with no ``name`` raised a KeyError inside
``build()``, answered as "404 unknown workspace"; a helper listing a tool the agent lacks
was built silently (the child registry drops unknown names, against subagents C5 "the
child's tools are a declared subset of the parent's"); subagents on with no helper listed,
skills (no skills source exists) and mcp_auth (no MCP connection is wired:
``ext/mcp.py`` ``sdk_transport`` always raises) were accepted; the recorded G7 runs show
the assistant writing ``store_path`` (2 of 90 proposals), which a local build honours —
asked for by the compiler's own refusal of proactive_triggers ("set store_path"; R4,
2026-10-04), as code_mode's asks for a sandbox.

The owner's decisions (2026-10-05): D1 keep subagents and validate the helper list the
assistant writes (X1 stays reachable); D2 the helper caps are NET-NEW (REFERENCE-PARAMETERS
§13). The list's shape and caps are checked in ``resolve()`` for every path (confirm too);
the refusals that change what the assistant may design are keyed to prompt p9, so p8
answers byte for byte (``tests/test_brain_p9.py``). Refuse, never strip.

Attack-asserting: each forbidden design REFUSES at proposal and writes nothing.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agentogami import buildspec_limits
from agentogami.buildspec_schema import BuildSpecError, list_archetypes, load_archetype, resolve
from brain import facts
from brain.hosted_spec import _compile_workspace_proposal
from brain.prompt import render_system_prompt
from brain.tools import _check_research_citation, _compiled_part, _design_refusal
from brain.ext.research import ResearchStore, research_handlers
from brain.ext.workspace import WorkspaceStore
from tests.legacy_brain_names import names as legacy_tool_names

FIX = Path(__file__).resolve().parent / "fixtures" / "research"
B14 = FIX / "pack-b14-budgets.js"          # TEST FIXTURE: the labelled b14 budgets subset
B14_ID = "610e405cf3707e32"
_DOCS = Path(__file__).resolve().parents[1] / "docs" / "REFERENCE-PARAMETERS.md"

# X1's helper as the confirmation re-run recorded it (runs/g7/2026-10-04-confirm): no tools,
# a 405-character prompt. It must stay a valid design.
X1_HELPER = {"name": "group-summarizer",
             "description": "Summarizes one long report into its key points.",
             "system_prompt": "x" * 405, "tools": []}


def _helper(name="checker", **kw) -> dict:
    return {"name": name, "description": "checks totals", "system_prompt": "You check.",
            "tools": [], **kw}


def _spec(toggles=None, **extra) -> dict:
    return {"v": 1, "toggles": toggles or {}, "system_prompt": "Answer from the handbook.",
            **extra}


# --------------------------------------------------------------------------- #
# resolve(): the helper list's shape and caps, for every path
# --------------------------------------------------------------------------- #

class TestResolveChecksTheHelperList:
    @pytest.mark.parametrize("helpers, says", [
        ("checker", "list"),
        ({"name": "checker"}, "list"),
        (["checker"], "object"),
        ([{"description": "no name"}], "name"),
        ([_helper(name="")], "name"),
        ([_helper(name="   ")], "name"),
        ([_helper(name=7)], "name"),
        ([_helper(), _helper()], "'checker'"),
        ([_helper(model="gpt-x")], "model"),
        ([_helper(max_turns=999)], "max_turns"),
        ([_helper(description=3)], "description"),
        ([_helper(system_prompt=["a"])], "system_prompt"),
        ([_helper(tools="recall")], "tools"),
        ([_helper(tools=[1])], "tools"),
    ])
    def test_a_malformed_list_is_refused_naming_the_field(self, helpers, says) -> None:
        with pytest.raises(BuildSpecError, match="subagents") as err:
            resolve(_spec({"subagents": True}, subagents=helpers))
        assert says in str(err.value)

    def test_more_helpers_than_the_cap_are_refused(self) -> None:
        cap = buildspec_limits.SUBAGENT_HELPERS_MAX
        helpers = [_helper(name=f"h{i}") for i in range(cap + 1)]
        with pytest.raises(BuildSpecError, match=f"at most {cap}"):
            resolve(_spec({"subagents": True}, subagents=helpers))
        resolve(_spec({"subagents": True}, subagents=helpers[:cap]))

    def test_a_prompt_over_the_cap_is_refused(self) -> None:
        cap = buildspec_limits.SUBAGENT_PROMPT_MAX_CHARS
        with pytest.raises(BuildSpecError, match=f"{cap:,}"):
            resolve(_spec({"subagents": True},
                          subagents=[_helper(system_prompt="x" * (cap + 1))]))
        resolve(_spec({"subagents": True}, subagents=[_helper(system_prompt="x" * cap)]))

    def test_x1_s_helper_and_an_empty_list_stay_valid(self) -> None:
        resolve(_spec({"subagents": True, "planning_tools": True}, subagents=[X1_HELPER]))
        resolve(_spec(subagents=[]))
        resolve(_spec(subagents=None))

    def test_every_shipped_archetype_still_resolves_with_its_helpers(self) -> None:
        for name in list_archetypes():           # coding/research: subagents with no list
            resolve(load_archetype(name))

    def test_the_caps_are_labelled_with_rows(self) -> None:
        assert (buildspec_limits.SUBAGENT_HELPERS_MAX, buildspec_limits.SUBAGENT_PROMPT_MAX_CHARS) == (5, 2_000)
        text = _DOCS.read_text(encoding="utf-8")
        for name, label in (("SUBAGENT_HELPERS_MAX", "NET-NEW"),
                            ("SUBAGENT_PROMPT_MAX_CHARS", "PROPOSED")):
            row = next((line for line in text.splitlines() if f"`{name}`" in line), None)
            assert row is not None and label in row, name




# the p9 design checks (`_design_refusal`, once run inside the legacy propose_spec, now inside check_spec / the proposal)
# --------------------------------------------------------------------------- #

AGENT_TOOLS = frozenset({"remember", "recall", "forget"})


def _refusal(spec: dict, tools=None):
    """`_design_refusal` over a design the way the p9 check ran it: the compiled part resolved, the agent's tools supplied
    by the caller (the composer's report in `draft_check`). None means the design may go forward."""
    return _design_refusal(spec, resolve(_compiled_part(spec)), (lambda: tools) if tools is not None else None)


class TestP9RefusesWhatTheBuildCannotHonour:
    def test_helpers_on_with_none_listed_is_refused_naming_the_field(self) -> None:
        out = _refusal(_spec({"subagents": True}))
        assert out.startswith("REFUSED") and '"subagents"' in out and "lists no helper" in out

    def test_a_helper_list_with_helpers_off_is_refused(self) -> None:
        out = _refusal(_spec(subagents=[_helper()]))
        assert out.startswith("REFUSED") and "subagents is off" in out

    def test_a_helper_tool_the_agent_lacks_is_refused_naming_it(self) -> None:
        spec = _spec({"subagents": True, "external_memory": True},
                     subagents=[_helper(tools=["recall", "send_email"])])
        out = _refusal(spec, AGENT_TOOLS)
        assert out is not None and "'send_email'" in out and "recall" in out          # the agent's tools listed
        assert "'recall'" not in out.split("does not have")[0]                         # only the missing one named

    def test_a_helper_cannot_be_given_the_spawn_tool(self) -> None:
        out = _refusal(_spec({"subagents": True}, subagents=[_helper(tools=["spawn"])]), AGENT_TOOLS)
        assert out is not None and "'spawn'" in out

    def test_a_helper_with_the_agent_s_own_tools_is_accepted(self) -> None:
        spec = _spec({"subagents": True, "external_memory": True},
                     subagents=[_helper(tools=["recall"])])
        assert _refusal(spec, AGENT_TOOLS) is None

    def test_x1_s_design_is_accepted(self) -> None:
        assert _refusal(_spec({"subagents": True, "planning_tools": True}, subagents=[X1_HELPER])) is None

    @pytest.mark.parametrize("card", ["skills", "mcp_auth"])
    def test_a_card_this_build_cannot_use_is_refused(self, card) -> None:
        out = _refusal(_spec({card: True}))
        assert out.startswith("REFUSED") and f"{card} is not usable in this build" in out

    def test_code_mode_is_refused_with_its_reasons(self) -> None:
        out = _refusal(_spec({"code_mode": True}, sandbox={"tier": "container"}))
        assert out.startswith("REFUSED")
        assert "code_mode is not usable in this build" in out
        assert "'sandbox'" in out                                  # the platform's field too

    @pytest.mark.parametrize("toggles, card", [
        ({"planning_tools": True, "proactive_triggers": True}, "proactive_triggers"),
        ({"code_mode": True}, "code_mode"),
    ])
    def test_a_card_never_asks_for_a_setting_only_the_platform_sets(self, toggles, card) -> None:
        # the ratchet: the G7 run of 2026-10-04 (R4) got "proactive_triggers requires durable
        # persistence: set store_path" and wrote one; p9 would then refuse the store_path, a
        # loop. The card is named as not usable instead, and the setting is never asked for.
        out = _refusal(_spec(toggles))
        assert out.startswith("REFUSED") and f"{card} is not usable in this build" in out
        assert "set store_path" not in out and "set sandbox.tier" not in out

    def test_r4_s_recorded_design_gets_one_refusal_and_its_redesign_is_accepted(self) -> None:
        toggles = {"planning_tools": True, "external_memory": True}
        out = _refusal(_spec({**toggles, "proactive_triggers": True}, store_path="state/plumber-agent"))
        assert out.startswith("REFUSED")
        assert "'store_path' is set by the platform" in out
        assert "proactive_triggers is not usable in this build" in out
        assert _refusal(_spec(toggles)) is None

    def test_the_refusal_names_the_citations_of_a_card_to_drop(self) -> None:
        spec = _spec({"planning_tools": True, "proactive_triggers": True},
                     research={"snapshot_id": B14_ID,
                               "recommendations": ["planning_tools.R1",
                                                   "proactive_triggers.R1"]})
        out = _refusal(spec)
        assert out.startswith("REFUSED")
        assert "redesign without it, and drop its citation(s) proactive_triggers.R1" in out
        assert "planning_tools.R1" not in out

    def test_a_malformed_toggle_of_such_a_card_is_still_the_compiler_s(self) -> None:
        with pytest.raises(BuildSpecError, match="must be true/false"):
            _refusal(_spec({"skills": "yes"}))

    def test_a_card_the_compiler_adds_is_named_as_added(self, monkeypatch) -> None:
        monkeypatch.setitem(facts.NOT_USABLE, "external_memory", "a test reason")
        out = _refusal(_spec({"rag_quality": True}))
        assert out.startswith("REFUSED")
        assert ("external_memory is not usable in this build (the compiler added it for a "
                "card you chose): a test reason") in out

    @pytest.mark.parametrize("field, value", [
        ("memory_path", "C:/Users/someone/notes.jsonl"), ("store_path", "transcript.jsonl"),
        ("skills_roots", ["C:/"]), ("skills_user_root", "skills"),
        ("mcp", {"servers": [{"name": "x", "kind": "stdio", "command": "python"}]}),
        ("sandbox", {"tier": "none", "workspace": "C:/"}),
    ])
    def test_a_platform_field_is_refused_never_stripped(self, field, value) -> None:
        toggles = {"external_memory": True} if field == "memory_path" else {}
        out = _refusal(_spec(toggles, **{field: value}))
        assert out.startswith("REFUSED") and f"'{field}'" in out and "set by the platform" in out

    def test_one_refusal_names_every_problem(self) -> None:
        # the cheap path (HE item 7): fix everything in one retry
        out = _refusal(_spec({"subagents": True, "skills": True}, store_path="t.jsonl"))
        assert out.startswith("REFUSED")
        for part in ("'store_path'", "skills is not usable", "lists no helper"):
            assert part in out

    def test_a_stale_citation_refusal_names_the_snapshot(self, tmp_path) -> None:
        # G7 F3 reads the research refusal on every attempt that cites a stale snapshot
        rs = ResearchStore(tmp_path / ".platform")
        rs.copy_in(B14, B14_ID)
        spec = _spec({"subagents": True}, research={"snapshot_id": "0" * 16, "recommendations": []})
        refusal, _, _ = _check_research_citation(rs, resolve(_compiled_part(spec)))
        assert refusal.startswith("REFUSED: the spec cites snapshot")


class TestP9TellsTheAssistantFirst:
    def test_the_ladder_marks_the_cards_it_cannot_use(self) -> None:
        text = " ".join(render_system_prompt(stage="understand", prompt_version="p9",
                                             tools=legacy_tool_names("v0", "p9")).split())
        for card in ("skills", "mcp_auth", "code_mode"):
            assert f"({card}) ⇢" in text
            assert text.split(f"({card}) ⇢")[1].split(" - ")[0].count("NOT USABLE") == 1
        assert "or the agent has none" not in text

    def test_research_what_is_built_lists_them(self, tmp_path) -> None:
        rs = ResearchStore(tmp_path / ".platform")
        rs.copy_in(B14, B14_ID)
        out = research_handlers(rs, this_build=facts.this_build(intake=False, connections=False, p9=True))[
            "research_what_is_built"]()
        built = json.loads(out.output)["this_build"]
        assert set(built["not_usable_in_this_build"]) == {"skills", "mcp_auth", "code_mode",
                                                         "proactive_triggers"}
        assert built["not_usable_in_this_build"] == facts.NOT_USABLE


# --------------------------------------------------------------------------- #
# The confirm route: a helper with no name is a typed refusal, not "unknown workspace"
# --------------------------------------------------------------------------- #





def test_compiling_a_helper_with_no_name_is_a_typed_refusal(tmp_path) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    ws_id = store.create()
    content = json.dumps(_spec({"subagents": True}, subagents=[{"description": "no name"}]))
    store.write_file(ws_id, "design/proposed-spec.json", content, "brain")
    before = store.status(ws_id)
    with pytest.raises(BuildSpecError) as refusal:
        _compile_workspace_proposal(store, ws_id, content, hosted=False)
    assert "name" in str(refusal.value) and "unknown workspace" not in str(refusal.value)
    assert store.status(ws_id) == before
