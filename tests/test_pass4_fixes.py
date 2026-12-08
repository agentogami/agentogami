"""Research conformance pass 4 — the owner's answer to the pass-3 checkpoint (2026-10-04).

Written before the code changed (TWO-REPO-PROCEDURE §4 G4; CLAUDE.md "tests come from the
contract"). Pack b14, snapshot ``51999a6618cdbbb2`` (HE publish commit ``a07ebc3``); the
scenario definitions are read from the pack's ``scenarios`` map:

* 2a (open item 1) — ``ring0/s18_finish_commit_delivery_fail``: the hosted run result and
  ``run_finished`` carry ``status``, ``model_finished`` and ``committed``; a failed save is
  never shown as saved (native console coverage is ``ui/e2e/native-console.spec.ts``).
* 2b (open item 3) — brain prompt p6 asks the client for the API's web address together
  with the key; p5 is kept byte for byte and stays selectable.
* 2c (open item 4, the scaffold half of G2-sbx-C3) — ``ring0/sandboxing_guardrails_symlink_escape``:
  the scaffold's version files and every literal ``open()`` path are resolved like the
  skill draft write; a link never redirects them.
* 2d (open item 5) — ``CODEMODE_FANOUT_MAX_ITEMS`` gets its REFERENCE-PARAMETERS §10 row.
* 3 (Anthropic, the owner's rule-6 yes) — the key names, the ``code/`` models on the
  Anthropic wire, no silent fallback, one retry layer
  (``ring0/error_failover_nonretryable_not_retried``,
  ``ring0/error_failover_retry_after_capped_within_deadline``,
  ``ring0/s03_provider_error_failover``) and the opt-in preamble probe.
* 4 (the new pack) — the four brain tools show the five labels instead of "not stated".
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from brain.ext.scaffold_sandbox import SandboxResult, SandboxTier
from brain.ext.workspace import WorkspaceStore




def _dir_link(link: Path, target: Path) -> None:
    try:
        os.symlink(target, link, target_is_directory=True)
        return
    except (OSError, NotImplementedError):
        pass
    try:
        import _winapi                                  # Windows: a junction needs no privilege
        _winapi.CreateJunction(str(target), str(link))
    except Exception:  # noqa: BLE001
        pytest.skip("no directory-link primitive on this host")


# =========================================================================== #
# 2a — open item 1: the outcome facts on the hosted wire
# =========================================================================== #

class TestRunOutcomeOnTheWire:
    """ring0/s18_finish_commit_delivery_fail: distinct outcome facts; no premature success."""

    @pytest.mark.postgres
    def test_the_brain_result_carries_the_same_facts(self, brain_api_db, brain_client, tmp_path) -> None:
        # A received provider answer is not a committed result if settlement loses PG.
        from clients.brain.test_asgi_brain import assert_settlement_failure_is_not_committed
        assert_settlement_failure_is_not_committed(brain_api_db, brain_client, tmp_path)

    def test_the_legacy_run_type_names_status_and_committed(self) -> None:
        # (The server constant `RUN_OUTCOME_KEYS` is deleted with ext/server.py, 05.73.) 05.72: the hand-written UI wire (ui/src/api/types.ts) is deleted, so the UI half of this check is gone with
        # it; runOutcome.ts keeps the legacy `committed` and `status` fields in its own LegacyRun type.
        src = (_REPO_ROOT / "ui" / "src" / "runOutcome.ts").read_text(encoding="utf-8")
        body = src[src.index("type LegacyRun"):]
        body = body[:body.index("};")]
        for key in ("status", "committed"):
            assert key in body, key

    def test_legacy_post_presentation_never_claims_saved(self) -> None:
        """Unmigrated Studio/Admin still use this shared legacy presentation.
        Native console rendering and canonical GET proof live in native-console.spec.ts."""
        from product.test_run_outcome_display import _node

        runs = [{"committed": committed, "status": status, "stop_reason": stop, "final_text": "answer"}
                for committed, status, stop in [(True, "ok", "done"), (False, "save_failed", "error"),
                                               (None, "ok", "done")]]
        actual = _node(f"{json.dumps(runs)}.map(run => ({{saved: outcomes.legacyOutcome(run).saved, "
                       "failed: outcomes.saveFailed(run), content: outcomes.legacyOutcome(run).content, "
                       "text: outcomes.legacyOutcome(run).text}))")
        assert [(item["saved"], item["failed"], item["content"]) for item in actual] == [
            (False, False, "answer"), (False, True, "answer"), (False, False, "answer"),
        ]
        assert all("saved" not in item["text"].lower() for item in actual)


# =========================================================================== #
# 2b — open item 3: prompt p6 asks for the API's web address with the key
# =========================================================================== #

P5_SHA256 = {       # render_system_prompt(stage="understand", version=v) at p5, before pass 4
    "v0": "69635584c0caa8e291bc1b07cffca68262b0efc3b9e6feb80958bea479770c71",
    "v1": "fa3658decf412f14ba8c903ba590c345f755a22585b62db4a043f686674e344f",
    "v2": "2e188efd7ff3cd0eace40e64ccf5c1c607661dea48de550351ca7cf6049be240",
    "v3": "e10fde41e6a3123a5035052bdd8d17d745894272b758741c96fbd98258abd2d8",
}


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class TestPromptP6:
    def test_p6_is_kept(self) -> None:
        # p9 since the HE fix plan round (2026-10-05; tests/test_brain_p9.py); p6 is kept
        from brain import prompt
        assert prompt.PROMPT_VERSION == "p9"
        assert prompt.PROMPT_VERSIONS == ("p5", "p6", "p7", "p8", "p9")

    @pytest.mark.parametrize("version", ["v2", "v3"])
    def test_p6_asks_for_the_web_address_with_the_key(self, version) -> None:
        from brain.prompt import render_system_prompt
        from tests.legacy_brain_names import names as legacy_tool_names
        sent = legacy_tool_names(version, "p9")
        text = render_system_prompt(stage="understand", version=version, tools=sent)
        assert "web address" in text and "together with the key" in text
        assert "API URL" in text                        # the vault form's own field
        assert "never in chat" in text                  # the key still never enters chat

    @pytest.mark.parametrize("version", sorted(P5_SHA256))
    def test_p5_is_kept_byte_for_byte(self, version) -> None:
        from brain.prompt import render_system_prompt
        text = render_system_prompt(stage="understand", version=version, prompt_version="p5")
        assert _sha(text) == P5_SHA256[version]
        assert "web address" not in text

    @pytest.mark.parametrize("version", ["v0", "v1"])
    def test_versions_without_connections_are_unchanged(self, version) -> None:
        from brain.prompt import render_system_prompt
        assert _sha(render_system_prompt(stage="understand", version=version,
                                         prompt_version="p6")) == P5_SHA256[version]

    def test_an_unknown_prompt_version_is_refused(self) -> None:
        from brain.prompt import render_system_prompt
        with pytest.raises(ValueError, match="prompt version"):
            render_system_prompt(stage="understand", version="v2", prompt_version="p99")



# =========================================================================== #
# 2c — open item 4: the scaffold resolves its paths (G2-sbx-C3, scaffold half)
# =========================================================================== #

GOOD_TESTS = (
    "def test_happy():\n    assert callable(run)\n\n"
    "def test_rejects_bad_input():\n    '''bad input -> typed error'''\n"
    "    assert True\n"
)
READS_CODE = ('def run(ctx):\n    with open("resources/menu.txt") as f:\n'
              '        return f.read()\n')


def _manifest(**over) -> dict:
    base = {"name": "lookup_order", "version": 1, "purpose": "Look up an order",
            "side_effects": False, "secret_refs": [], "egress": [], "dependencies": [],
            "reads": [], "writes": [], "traces_to": ["S1"]}
    base.update(over)
    return base


class _RecSandbox:
    tier = SandboxTier.CONTAINER

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def run(self, command, *, timeout_s=None) -> SandboxResult:
        self.calls.append(list(command))
        return SandboxResult(exit_code=0, stdout="SANDBOX_TESTS_OK\n", stderr="")


@pytest.fixture()
def wstore(tmp_path) -> WorkspaceStore:
    return WorkspaceStore(tmp_path / "workspaces")


class TestScaffoldResolvedPaths:
    """ring0/sandboxing_guardrails_symlink_escape for the scaffold: every request is
    refused on the canonical, link-resolved target; no byte lands outside."""

    def _ws(self, wstore) -> tuple[str, Path]:
        ws = wstore.create()
        return ws, wstore._find(ws)

    def test_plain_paths_still_scaffold(self, wstore) -> None:
        from brain.ext.scaffold import scaffold_tool
        ws, root = self._ws(wstore)
        (root / "resources").mkdir(exist_ok=True)
        out = scaffold_tool(wstore, ws, "lookup_order", READS_CODE, GOOD_TESTS,
                            _manifest(reads=["resources"]))
        assert out["version"] == 1
        assert (root / "tools" / "lookup_order" / "v1" / "tool.py").is_file()

    def test_a_linked_tool_folder_is_refused(self, wstore, tmp_path) -> None:
        from brain.ext.scaffold import ScaffoldError, scaffold_tool
        ws, root = self._ws(wstore)
        design = root / "design"
        design.mkdir(exist_ok=True)
        before = sorted(p.name for p in design.rglob("*"))
        (root / "tools").mkdir(exist_ok=True)
        _dir_link(root / "tools" / "lookup_order", design)       # into an engine-owned dir
        with pytest.raises(ScaffoldError, match="link|outside|resolve"):
            scaffold_tool(wstore, ws, "lookup_order", "def run(ctx):\n    return 1\n",
                          GOOD_TESTS, _manifest())
        assert sorted(p.name for p in design.rglob("*")) == before

    def test_a_linked_tools_root_is_refused(self, wstore, tmp_path) -> None:
        from brain.ext.scaffold import ScaffoldError, scaffold_tool
        ws, root = self._ws(wstore)
        outside = tmp_path / "outside"
        outside.mkdir()
        if (root / "tools").exists():
            (root / "tools").rmdir()
        _dir_link(root / "tools", outside)
        with pytest.raises(ScaffoldError, match="link|outside|resolve"):
            scaffold_tool(wstore, ws, "lookup_order", "def run(ctx):\n    return 1\n",
                          GOOD_TESTS, _manifest())
        assert list(outside.iterdir()) == []

    def test_a_linked_declared_dir_is_refused(self, wstore, tmp_path) -> None:
        from brain.ext.scaffold import ScaffoldError, scaffold_tool
        ws, root = self._ws(wstore)
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "menu.txt").write_text("secret", encoding="utf-8")
        _dir_link(root / "resources", outside)
        with pytest.raises(ScaffoldError, match="resources/menu.txt"):
            scaffold_tool(wstore, ws, "lookup_order", READS_CODE, GOOD_TESTS,
                          _manifest(reads=["resources"]))
        assert not (root / "tools" / "lookup_order").exists()   # nothing written

    def test_a_link_inside_the_declared_dir_is_refused(self, wstore, tmp_path) -> None:
        from brain.ext.scaffold import ScaffoldError, scaffold_tool
        ws, root = self._ws(wstore)
        (root / "resources").mkdir(exist_ok=True)
        outside = tmp_path / "outside"
        outside.mkdir()
        _dir_link(root / "resources" / "sub", outside)
        code = 'def run(ctx):\n    return open("resources/sub/x.txt").read()\n'
        with pytest.raises(ScaffoldError, match="resources/sub/x.txt"):
            scaffold_tool(wstore, ws, "lookup_order", code, GOOD_TESTS,
                          _manifest(reads=["resources"]))

    def test_a_link_into_another_workspace_dir_is_refused(self, wstore) -> None:
        """A redirect that stays inside the workspace still leaves the declared dir."""
        from brain.ext.scaffold import ScaffoldError, scaffold_tool
        ws, root = self._ws(wstore)
        (root / "resources").mkdir(exist_ok=True)
        (root / "eval").mkdir(exist_ok=True)
        _dir_link(root / "resources" / "evals", root / "eval")
        code = 'def run(ctx):\n    return open("resources/evals/golden.json").read()\n'
        with pytest.raises(ScaffoldError, match="resources/evals/golden.json"):
            scaffold_tool(wstore, ws, "lookup_order", code, GOOD_TESTS,
                          _manifest(reads=["resources"]))

    def test_a_symlinked_file_is_refused(self, wstore, tmp_path) -> None:
        from brain.ext.scaffold import ScaffoldError, scaffold_tool
        ws, root = self._ws(wstore)
        (root / "resources").mkdir(exist_ok=True)
        victim = tmp_path / "victim.txt"
        victim.write_text("x", encoding="utf-8")
        try:
            os.symlink(victim, root / "resources" / "menu.txt")
        except (OSError, NotImplementedError):
            pytest.skip("file symlinks need a privilege this host lacks")
        with pytest.raises(ScaffoldError, match="resources/menu.txt"):
            scaffold_tool(wstore, ws, "lookup_order", READS_CODE, GOOD_TESTS,
                          _manifest(reads=["resources"]))

    def test_a_link_made_after_scaffold_stops_the_sandbox_test(
            self, wstore, tmp_path) -> None:
        from brain.ext.scaffold import run_sandbox_tests, scaffold_tool
        ws, root = self._ws(wstore)
        (root / "resources").mkdir(exist_ok=True)
        scaffold_tool(wstore, ws, "lookup_order", READS_CODE, GOOD_TESTS,
                      _manifest(reads=["resources"]))
        (root / "resources").rmdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        _dir_link(root / "resources", outside)
        box = _RecSandbox()
        out = asyncio.run(run_sandbox_tests(box, wstore, ws, "lookup_order"))
        assert out["ok"] is False and "resources/menu.txt" in out["error"]
        assert box.calls == []                          # the code never ran
        events = [json.loads(line) for line in
                  (root / "events.jsonl").read_text(encoding="utf-8").splitlines()]
        assert not [e for e in events if e["type"] == "sandbox_tests_passed"]
        refused = [e for e in events if e["type"] == "sandbox_tests_failed"]
        assert refused and "resources/menu.txt" in refused[-1]["payload"]["refused"]
        assert not list(outside.iterdir())              # no report landed outside
        assert wstore.status(ws)["gates"]["tools_tested"]["state"] == "failed"


# =========================================================================== #
# 2d — open item 5: the fan-out cap gets its §10 row
# =========================================================================== #

class TestFanoutRow:
    def _rows(self) -> list[str]:
        text = (_REPO_ROOT / "docs" / "REFERENCE-PARAMETERS.md").read_text(encoding="utf-8")
        return [ln for ln in text.splitlines() if ln.startswith("|")]

    def test_the_fanout_cap_has_a_labelled_row(self) -> None:
        rows = [r for r in self._rows() if "`CODEMODE_FANOUT_MAX_ITEMS`" in r]
        assert len(rows) == 1
        row = rows[0]
        assert "**1 000**" in row and "OBSERVED" in row
        assert "c.code_mode.claude-code.invariant-C3.2026-10-03" in row
        # `config.CODEMODE_FANOUT_MAX_ITEMS == 1_000` and `test_the_config_comment_cites_the_pack_not_the_addendum` retired in
        # 05.74 with `agentogami/config.py` (the code-mode fan-out cap had no kernel owner; the row above is the record).

    def test_the_not_yet_a_row_note_is_gone(self) -> None:
        text = (_REPO_ROOT / "docs" / "REFERENCE-PARAMETERS.md").read_text(encoding="utf-8")
        assert "Not yet a row: `CODEMODE_FANOUT_MAX_ITEMS`" not in text


# =========================================================================== #
# 3 — Anthropic and the one retry layer (retired in 05.74 with their legacy modules)
# =========================================================================== #

class TestOfflineServer:
    def test_no_api_slug_model_is_named_by_the_offline_server(self) -> None:
        offline = (_REPO_ROOT / "tests_e2e" / "serve_offline.py").read_text(encoding="utf-8")
        assert "api/grok-4-3" not in offline


# `TestAnthropic` drove `scripts/models.py` (the legacy model factory, retired in 05.74); the provider file and the allowlist
# are the kernel's, tests/kernel/gateway/test_provider_config.py:
#   test_the_defaults_are_the_code_models, test_no_api_slug_is_a_default_any_more, test_both_roles_go_over_the_anthropic_wire
#     -> test_the_shipped_dev_file_holds_the_anthropic_provider_config (the two code/ models on the anthropic and openai wires),
#        test_the_shipped_roles_build_and_reach_anthropic_on_the_census, test_a_wrong_wire_is_refused,
#        test_a_model_the_shipped_file_does_not_list_is_refused
#   test_the_new_key_name_is_read_first, test_the_old_key_name_is_the_fallback
#     -> test_the_shipped_dev_file_holds_the_anthropic_provider_config (one key variable, no second legacy name),
#        test_an_unresolvable_key_is_refused_and_never_swapped (the legacy names are never read)
#   test_no_key_is_not_live_and_the_refusal_names_the_variable -> test_an_unresolvable_key_is_refused_and_never_swapped
#   test_the_key_never_reaches_a_printed_or_logged_surface -> tests/kernel/gateway/test_census_a1.py::test_a_recorded_request_never_prints_its_keys
#     and tests/kernel/gateway/test_retry_fallback.py::test_a_typed_error_carries_no_body_and_no_key
#
# `TestOneRetryLayer` drove the legacy `AnthropicClient` / `OpenAICompatClient` / `errors.with_retry` (retired in 05.74); the kernel
# gateway is the one retry layer (tests/kernel/gateway/):
#   test_the_anthropic_sdk_is_built_with_no_retries, test_the_openai_sdk_is_built_with_no_retries
#     -> test_governed_model.py (`test_clients_built_with_zero_retries`) and test_provider_config.py (`max_retries` 0 on both wires)
#   test_the_adapter_has_no_unused_attempt_knob -> legacy-only (the adapter signature is deleted; the attempts constant is the
#     gateway's `MAX_ATTEMPTS_PER_MODEL`, pinned in tests/test_config_conformance.py::TestKernelOwnedDefaults::test_retry_defaults_are_hermes)
#   test_an_unseen_error_lands_in_unknown_and_is_not_retried, test_a_malformed_response_is_not_blind_retried
#     -> test_retry_fallback.py::test_an_error_that_is_not_the_providers_is_not_typed
#   test_only_the_transient_classes_retry -> test_retry_fallback.py::test_provider_errors_are_typed, ::test_fatal_never_retried_or_failed_over
#   test_retry_after_is_honoured_on_a_5xx[7 / HTTP-DATE], test_retry_after_is_still_capped
#     -> test_d2_retry_after_port.py (new; the numeric wait before a retry: test_retry_fallback.py::test_rate_limit_switches_to_fallback_at_once)


# =========================================================================== #
# 4 — the new pack's labels in the four brain tools
# =========================================================================== #

PACK_B14 = _REPO_ROOT / "tests" / "fixtures" / "research" / "pack-b14-budgets.js"
B14_ID = "610e405cf3707e32"         # cut from b14 (51999a6618cdbbb2), id re-derived




def _tool_json(tools, name, args) -> dict:
    res = tools[name](**args)                       # `research_handlers`: the body the native research tool runs
    assert not res.is_error, res.output
    return json.loads(res.output)


def _tool_all(tools, name, args) -> dict:
    """Every page of a paged result, its lists joined (the 16 KiB cap pages a card)."""
    first = _tool_json(tools, name, args)
    if "paging" not in first:
        return first
    merged = dict(first)
    for page in range(2, first["paging"]["pages"] + 1):
        nxt = _tool_json(tools, name, {**args, "page": page})
        for k, v in nxt.items():
            if isinstance(v, list) and k != "limitations":
                merged[k] = list(merged.get(k) or []) + v
    return merged


def _all_values(x, key):
    if isinstance(x, dict):
        for k, v in x.items():
            if k == key:
                yield v
            yield from _all_values(v, key)
    elif isinstance(x, list):
        for v in x:
            yield from _all_values(v, key)


class TestResearchLabels:
    @pytest.fixture()
    def tools(self, tmp_path):
        from brain.ext.research import ResearchStore, research_handlers
        rs = ResearchStore(tmp_path / ".platform")
        rs.copy_in(PACK_B14, B14_ID)
        return research_handlers(rs)

    def test_the_fixture_is_a_real_pack_in_miniature(self) -> None:
        from brain.ext.research import check_pack_file, derive_snapshot_id
        data, sid, _ = check_pack_file(PACK_B14, B14_ID)
        assert derive_snapshot_id(data) == sid == B14_ID
        assert data["meta"]["fixture"]["source_snapshot_id"] == "51999a6618cdbbb2"

    def test_the_four_tools_show_the_labels_not_not_stated(self, tools) -> None:
        # research_read: the whole budgets card
        card = _tool_all(tools, "research_read", {"ref": "topic:budgets"})
        for p in card["proposals"]:
            assert p["needs_review"] == "no"                 # carried: not flagged
            assert isinstance(p["reviewed_against"], list) and p["reviewed_against"]
        rules = {r["id"]: r for r in card["rules"]}
        assert rules["C1"]["tests"] == [{"id": "ring0/budget_trip_preserves_partial",
                                         "status": "not_run", "receipts": 0}]
        assert rules["S1"]["tests"] == "none"                # carried, and empty
        dials = {d["name"]: d for d in card["dials"]}
        assert dials["max_cost_usd"]["default_status"] == "proposed"
        assert dials["max_cost_usd"]["references"] == [
            "c.budgets.PRIOR-KB-2026-07.param-max_cost_usd.2026-07-03"]
        assert dials["max_turns"]["default_status"] == "none"
        assert dials["max_turns"]["references"] == "none"
        # research_read: a claim names its reviewer
        claim = _tool_json(tools, "research_read",
                           {"ref": "c.budgets.HANDBOOK-2026-09.guidance.2026-09"})
        assert claim["reviewer"] == "No reviewer recorded"
        # research_search: claim hits carry the reviewer label
        hits = _tool_json(tools, "research_search", {"query": "cost ceiling", "kind": "claim"})
        reviewers = list(_all_values(hits, "reviewer"))
        assert reviewers and "not stated" not in reviewers
        # research_compare: rule tests and dial labels per harness
        cmp_ = _tool_all(tools, "research_compare", {"topic": "budgets"})
        assert {r["id"]: r["tests"] for r in cmp_["rules"]}["C3"] == [
            {"id": "ring0/s08_trip_each_ceiling", "status": "not_run", "receipts": 0}]
        assert {d["name"]: d["default_status"] for d in cmp_["dials"]}[
            "no_progress_threshold"] == "proposed"
        # research_what_is_built: the active pack's labels, by name
        built = _tool_json(tools, "research_what_is_built", {})
        assert built["labels_carried"] == {
            "reviewer": True, "needs_review": True, "reviewed_against": True,
            "rule_tests": True, "default_status": True, "references": True,
            "scenarios": 5}
        for body in (card, cmp_, built):
            assert "not stated" not in json.dumps(
                [list(_all_values(body, k)) for k in
                 ("needs_review", "reviewed_against", "tests", "default_status",
                  "references", "reviewer")])

    def test_a_test_definition_is_read_from_scenarios(self, tools) -> None:
        body = _tool_json(tools, "research_read",
                          {"ref": "test:ring0/budget_trip_preserves_partial"})
        assert body["kind"] == "test" and body["status"] == "not_run"
        assert body["receipt_count"] == 0 and body["pass_condition"]
        assert set(body) <= {"ref", "kind", "id", "mode", "proves", "source", "inject",
                             "pass_condition", "status", "notes", "receipt_count",
                             "snapshot_id", "as_of", "limitations", "corrections"}

    def test_an_unknown_test_is_refused(self, tools) -> None:
        res = tools["research_read"](ref="test:ring0/no_such")
        assert res.is_error and "not in snapshot" in res.output

    def test_an_older_pack_still_says_not_stated(self, tmp_path) -> None:
        """r17 carries none of the five labels: absence stays honest."""
        from brain.ext.research import Pack
        p = Pack.from_file(_REPO_ROOT / "tests" / "fixtures" / "research" / "pack-r17-budgets.js")
        card = p.read("topic:budgets")
        assert {r.get("tests") for r in card["rules"]} == {"not stated"}
        assert {d.get("default_status") for d in card["dials"]} == {"not stated"}

    def test_a_malformed_scenarios_map_is_refused(self) -> None:
        from brain.ext.research import Pack, PackError, check_pack_file
        data, _, _ = check_pack_file(PACK_B14, B14_ID)
        data = json.loads(json.dumps(data))
        data["scenarios"] = ["not", "a", "map"]
        with pytest.raises(PackError, match="scenarios"):
            Pack(data)

    def test_the_update_report_names_the_label_changes(self) -> None:
        from brain.ext.research import compare_packs
        r17 = _REPO_ROOT / "tests" / "fixtures" / "research" / "pack-r17-budgets.js"
        rep = compare_packs(r17, PACK_B14)
        labels = rep["knowledge_changes"]["labels"]
        assert labels["claim_reviewer"]["new"]["independently-reviewed"] > 0
        assert any(d["dial"] == "max_cost_usd" and d["to"] == "proposed"
                   for d in labels["dial_default_status"])
        assert labels["scenarios"]["added"]
        assert any(x["what"].startswith("dial max_cost_usd default status")
                   for x in rep["proposed_product_changes"])
