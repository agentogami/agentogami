"""HE fix plan F4 (check-up agentogami-demo-2026-10-04; pack b14 `51999a6618cdbbb2`, topic
`budgets`): nothing bounded the limits a design sets, and the client confirmed a design it
was not shown.

Found at HEAD (the reflection, F4): ``resolve()`` checked only that a dial is a scalar, so a
NaN cost switched the cost cap off (``cost >= NaN`` is never true), a text count passed and
then failed inside ``build()``, negative values, booleans and 2.7 turns passed, an unknown
dial name was ignored, and a cost of 500 or 10,000 turns passed. The confirm route did not
run propose_spec's not-built check, so a spec written through the files API reached
``build()``'s refusal only after the old agent was quiesced.

The owner's values (D2, "use your recommendations", 2026-10-05): ceilings of 500 turns,
$10 and 1,800 s a run, NET-NEW, the largest shipped archetype's figures (REFERENCE-PARAMETERS
§3), so no archetype is refused. Attack-asserting: each forbidden dial REFUSES at proposal,
before anything is written.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest

from agentogami.buildspec_schema import (
    DIAL_CEILINGS, BuildSpecError, list_archetypes, load_archetype, resolve,
    resolved_defaults,
)
from brain.hosted_spec import _compile_workspace_proposal
from brain.ext.workspace import WorkspaceStore

_DOCS = Path(__file__).resolve().parents[1] / "docs" / "REFERENCE-PARAMETERS.md"


def _spec(**dials) -> dict:
    return {"v": 1, "toggles": {}, "dials": dials}


class TestResolveChecksEveryDial:
    @pytest.mark.parametrize("dials", [
        {"max_cost_usd": math.nan}, {"max_cost_usd": math.inf}, {"max_wall_clock_s": math.nan},
        {"max_cost_usd": -1.0}, {"max_cost_usd": 0}, {"max_wall_clock_s": 0},
        {"max_turns": 0}, {"max_turns": -3}, {"window_tokens": 0},
        {"max_turns": True}, {"max_cost_usd": False}, {"window_tokens": True},
        {"max_turns": 2.7}, {"max_turns": "many"}, {"max_cost_usd": "lots"},
        {"window_tokens": 1.5}, {"max_wall_clock_s": "900"},
    ])
    def test_a_bad_value_is_refused(self, dials) -> None:
        name = next(iter(dials))
        with pytest.raises(BuildSpecError, match=name):
            resolve(_spec(**dials))

    def test_the_nan_cap_no_longer_switches_the_cost_cap_off(self) -> None:
        # The worst case found: NaN passed, and the governor's `cost >= NaN` never trips.
        with pytest.raises(BuildSpecError, match="finite"):
            resolve(_spec(max_cost_usd=float("nan")))

    def test_an_unknown_dial_name_is_refused(self) -> None:
        with pytest.raises(BuildSpecError, match="auto_pay") as err:
            resolve(_spec(auto_pay=True))
        for known in ("max_cost_usd", "max_wall_clock_s", "max_turns", "window_tokens",
                      "max_tokens_hard"):
            assert known in str(err.value)

    @pytest.mark.parametrize("name, over, ceiling", [
        ("max_cost_usd", 500, "40"), ("max_turns", 10_000, "500"),
        ("max_wall_clock_s", 3600.0, "1800"),
    ])
    def test_a_dial_over_its_ceiling_is_refused_naming_it(self, name, over, ceiling) -> None:
        with pytest.raises(BuildSpecError, match=name) as err:
            resolve(_spec(**{name: over}))
        assert "ceiling" in str(err.value) and ceiling in str(err.value)

    def test_a_dial_at_its_ceiling_is_accepted(self) -> None:
        out = resolve(_spec(max_cost_usd=40, max_turns=500, max_wall_clock_s=1800))
        assert resolved_defaults(out)["max_turns"] == 500

    def test_the_ceilings_are_the_owner_s_values(self) -> None:
        assert DIAL_CEILINGS == {"max_cost_usd": 40.0, "max_turns": 500,
                                 "max_wall_clock_s": 1800.0}

    def test_every_shipped_archetype_still_resolves(self) -> None:
        names = list_archetypes()
        assert names
        for name in names:
            resolve(load_archetype(name))          # browser: 100 turns; research: 1800 s

    def test_good_values_and_the_hard_stop_are_unchanged(self) -> None:
        out = resolve(_spec(max_cost_usd=1.5, max_turns=7, max_wall_clock_s=60,
                            window_tokens=1_000_000, max_tokens_hard=50_000))
        assert out["dials"] == {"max_cost_usd": 1.5, "max_turns": 7, "max_wall_clock_s": 60,
                                "window_tokens": 1_000_000, "max_tokens_hard": 50_000}
        with pytest.raises(BuildSpecError, match="max_tokens_hard"):
            resolve(_spec(max_tokens_hard=0))

    def test_each_ceiling_has_a_labelled_row(self) -> None:
        text = _DOCS.read_text(encoding="utf-8")
        row = next((line for line in text.splitlines() if "`DIAL_CEILINGS`" in line), None)
        assert row is not None and "NET-NEW" in row
        for value in ("500", "$10", "1,800"):
            assert value in row


class TestTheDesignAssistantIsRefusedAtProposal:
    """05.74: the legacy propose_spec ran `resolve` and wrapped its refusal ("REFUSED by the compiler:"). The native proposal and
    `check_spec` run the same `resolve`/`to_agentspec` first (`draft_check._compiled`; twin
    `tests/clients/brain/test_check_spec.py::test_invalid_draft_reports_rejections`, rule `compile`), so these state the compiler's
    own refusals and the facts the proposal carries."""

    @pytest.mark.parametrize("dials, says", [
        ({"max_cost_usd": 500}, "ceiling"), ({"max_turns": "many"}, "max_turns"),
        ({"auto_pay": True}, "auto_pay"),
    ])
    def test_refused_by_the_compiler_before_anything_is_written(self, dials, says) -> None:
        with pytest.raises(BuildSpecError, match=says):
            resolve(_spec(**dials))

    def test_the_proposal_carries_the_limits_the_hash_covers(self) -> None:
        spec = {"v": 1, "toggles": {"rag_quality": True}, "dials": {"max_turns": 20}}
        resolved = resolve(spec)
        # the facts `BrainProposalDestination.execute` records beside the hash
        assert resolved["enabled_cards"] == ["external_memory", "rag_quality"]
        assert resolved["auto_enabled"] == ["external_memory"]
        limits = resolved_defaults(resolved)
        assert limits == resolved_defaults(resolve(spec))
        assert limits["max_turns"] == 20 and limits["max_cost_usd"] == 5.0


# --------------------------------------------------------------------------- #
# The confirm route runs the same check (a spec written through the files API)
# --------------------------------------------------------------------------- #







class TestConfirmRunsTheSameCheck:
    """The compile step a hosted proposal passes before anything is built (`ext/brain/hosted_spec._compile_workspace_proposal`)."""

    def test_a_written_spec_over_a_ceiling_is_refused_typed(self, tmp_path) -> None:
        store = WorkspaceStore(tmp_path / "workspaces")
        ws_id = store.create()
        content = json.dumps(_spec(max_cost_usd=500))
        store.write_file(ws_id, "design/proposed-spec.json", content, "brain")
        before = store.status(ws_id)
        with pytest.raises(BuildSpecError, match="ceiling"):
            _compile_workspace_proposal(store, ws_id, content, hosted=False)
        assert store.status(ws_id) == before

    def test_a_written_spec_with_a_not_built_card_is_refused(self, tmp_path) -> None:
        from agentogami.buildspec_schema import built_status
        unbuilt = built_status()["declared_not_built"]
        if not unbuilt:
            pytest.skip("every optional card is built")
        store = WorkspaceStore(tmp_path / "workspaces")
        ws_id = store.create()
        content = json.dumps({"v": 1, "toggles": {unbuilt[0]: True}})
        store.write_file(ws_id, "design/proposed-spec.json", content, "brain")
        before = store.status(ws_id)
        with pytest.raises(BuildSpecError) as refusal:
            _compile_workspace_proposal(store, ws_id, content, hosted=False)
        assert "declared but not built" in str(refusal.value) and unbuilt[0] in str(refusal.value)
        assert store.status(ws_id) == before
