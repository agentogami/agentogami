"""The research bridge (G5 Read): copy-in, corrections, pointer, the four read-only brain tools,
the one prompt rule, and provenance on each saved spec version.

Written from the contract first (TWO-REPO-PROCEDURE v1.2 §4 G5 and its copy-in steps, §8 A4,
§9, §11.2 items 3 and 5; FIRST-SLICE "Minimal safety and exit checks" 2–5), then the code:

  2. malformed, oversized, corrupt or unsupported input cannot replace the active bundle;
  3. missing review evidence stays provisional and tools cannot write or leak workspace data;
  4. unknown settings / unavailable compositions refuse;
  5. interrupted import, stale draft and rollback cannot erase a known correction.

Fixtures: two small packs cut from the published r17 (`2946e2d`, `61238d7e593a7a20`) and r16
(`9653a9f`, `b03c3f7f7386acb3`) packs — the `budgets` and `extension_hooks` topics, four harness
columns, the claims those cards cite plus a seed of history-state claims. Each fixture is a real
pack in miniature with its own re-derived id. Offline; no HE on disk; no model.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import agentogami
from brain.ext import research_limits
from agentogami.buildspec_schema import BuildSpecError, resolve, resolved_defaults
from brain.ext import research
from brain.ext.research import (
    Pack, PackError, ResearchError, ResearchStore, compare_packs,
    derive_snapshot_id, parse_pack_text, research_handlers,
)
from brain.ext.research_tools import make_research_tools
from brain.ext.workspace import WorkspaceError, WorkspaceStore
from agentogami.api import EffectClass
from brain.tools import _check_research_citation, _compiled_part

FIX = Path(__file__).resolve().parent / "fixtures" / "research"
PACK_A = FIX / "pack-r17-budgets.js"        # cut from r17 — the newer pack
PACK_B = FIX / "pack-r16-budgets.js"        # cut from r16 — the older pack
A_ID = "5d77445a3e406ebf"                   # the id "the owner types" for A
B_ID = "1efc3db9b6ee5191"                   # … and for B


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def _call(handlers, name, args):
    """The tool body the native research tool runs (`research_handlers`): an object with `.output` and `.is_error`."""
    return handlers[name](**args)


def _tree_digest(root: Path) -> str:
    """One hash over every file under ``root`` (name + bytes): unchanged ⇔ equal."""
    h = hashlib.sha256()
    if root.is_dir():
        for p in sorted(root.rglob("*")):
            if p.is_file():
                h.update(str(p.relative_to(root)).encode("utf-8"))
                h.update(p.read_bytes())
    return h.hexdigest()


def _rewrite(data: dict) -> str:
    """A pack text with its id re-derived from the (edited) content."""
    data = json.loads(json.dumps(data))
    data["meta"]["snapshot_id"] = derive_snapshot_id(data)
    return "window.KB = " + json.dumps(data, ensure_ascii=False, separators=(",", ":"),
                                      sort_keys=True) + ";\n"


@pytest.fixture()
def platform(tmp_path):
    ws_store = WorkspaceStore(tmp_path / "workspaces")
    return ws_store, ResearchStore(ws_store.root / ".platform")


# --------------------------------------------------------------------------- #
# §11.2 item 2 in miniature — the id is the content
# --------------------------------------------------------------------------- #

class TestPackIdentity:
    @pytest.mark.parametrize("path,typed", [(PACK_A, A_ID), (PACK_B, B_ID)])
    def test_typed_id_equals_in_file_id_equals_derived_id(self, path, typed) -> None:
        data = parse_pack_text(path.read_text(encoding="utf-8"))
        assert data["meta"]["schema"] == research.PACK_SCHEMA == 2
        assert data["meta"]["snapshot_id"] == typed
        assert derive_snapshot_id(data) == typed

    def test_derivation_is_the_exporters(self) -> None:
        # HE tools/kb/app_data.py:50,137 — remove meta.snapshot_id, sorted keys,
        # compact separators, no ASCII escaping, SHA-256, first 16 hex.
        data = parse_pack_text(PACK_A.read_text(encoding="utf-8"))
        d = json.loads(json.dumps(data))
        d["meta"].pop("snapshot_id")
        ser = json.dumps(d, sort_keys=True, ensure_ascii=False, allow_nan=False,
                         separators=(",", ":"))
        assert hashlib.sha256(ser.encode("utf-8")).hexdigest()[:16] == A_ID
        # the ASCII-escaping variant is NOT the exporter's derivation
        other = json.dumps(d, sort_keys=True, separators=(",", ":"))
        assert hashlib.sha256(other.encode("utf-8")).hexdigest()[:16] != A_ID


# --------------------------------------------------------------------------- #
# FIRST-SLICE check 2 / §11.2 item 3 — a bad file changes nothing, records nothing
# --------------------------------------------------------------------------- #

class TestCopyInRefusals:
    def _bad_files(self, tmp_path, monkeypatch) -> list[tuple[str, Path, str]]:
        text = PACK_A.read_text(encoding="utf-8")
        data = parse_pack_text(text)
        out = []

        def put(name, content):
            p = tmp_path / name
            p.write_text(content, encoding="utf-8")
            return p

        out.append(("cut short", put("short.js", text[: len(text) // 2]), A_ID))
        wrong_schema = json.loads(json.dumps(data))
        wrong_schema["meta"]["schema"] = 1
        ws_text = _rewrite(wrong_schema)
        out.append(("wrong schema", put("schema1.js", ws_text),
                    parse_pack_text(ws_text)["meta"]["snapshot_id"]))
        out.append(("wrong typed id", put("ok.js", text), B_ID))
        tampered = json.loads(json.dumps(data))
        tampered["meta"]["snapshot_id"] = "0000000000000000"
        out.append(("tampered in-file id",
                    put("tampered.js", "window.KB = " + json.dumps(tampered) + ";\n"),
                    "0000000000000000"))
        no_topics = json.loads(json.dumps(data))
        no_topics.pop("topics")
        out.append(("no topics", put("notopics.js", _rewrite(no_topics)),
                    derive_snapshot_id(no_topics)))
        out.append(("not a pack", put("plain.json", json.dumps({"meta": {}})), A_ID))
        out.append(("not even json", put("junk.js", "window.KB = {oops;"), A_ID))
        return out

    def test_each_bad_file_is_refused_and_nothing_changes(self, platform, tmp_path,
                                                          monkeypatch) -> None:
        _, rs = platform
        # with no active pack …
        assert rs.active_id() is None
        for why, path, typed in self._bad_files(tmp_path, monkeypatch):
            before = _tree_digest(rs.dir)
            with pytest.raises(PackError):
                rs.copy_in(path, typed)
            assert rs.active_id() is None, why
            assert _tree_digest(rs.dir) == before, why
            assert rs.corrections() == [], why
        # … and with one: the active pack stays, the corrections are untouched
        rs.copy_in(PACK_A, A_ID)
        n = len(rs.corrections())
        assert n > 0
        for why, path, typed in self._bad_files(tmp_path, monkeypatch):
            before = _tree_digest(rs.dir)
            with pytest.raises(PackError):
                rs.copy_in(path, typed)
            assert rs.active_id() == A_ID, why
            assert len(rs.corrections()) == n, why
            assert _tree_digest(rs.dir) == before, why

    def test_too_large_is_refused_before_reading(self, platform, monkeypatch) -> None:
        _, rs = platform
        monkeypatch.setattr(research_limits, "RESEARCH_PACK_MAX_BYTES", PACK_A.stat().st_size - 1)
        before = _tree_digest(rs.dir)
        with pytest.raises(PackError, match="too large"):
            rs.copy_in(PACK_A, A_ID)
        assert rs.active_id() is None
        assert _tree_digest(rs.dir) == before

    def test_an_unknown_id_cannot_be_activated(self, platform) -> None:
        _, rs = platform
        rs.copy_in(PACK_A, A_ID)
        with pytest.raises(ResearchError, match="no copied pack"):
            rs.activate(B_ID)
        assert rs.active_id() == A_ID


# --------------------------------------------------------------------------- #
# the three ordered steps, idempotence, lineage
# --------------------------------------------------------------------------- #

class TestCopyIn:
    def test_copy_in_records_then_switches(self, platform) -> None:
        _, rs = platform
        out = rs.copy_in(PACK_A, A_ID)
        assert out["snapshot_id"] == A_ID and out["previous"] is None
        assert rs.active_id() == A_ID
        active = rs.active()
        assert active["as_of"] == "2026-10-03" and active["path"] == f"packs/{A_ID}.js"
        # the copy is byte-identical and immutable by id
        assert (rs.packs_dir / f"{A_ID}.js").read_bytes() == PACK_A.read_bytes()
        # the corrections this pack brings: every history-state / disputed claim
        pack = Pack.from_file(PACK_A)
        expected = {c["key"] for c in pack.corrections()}
        recorded = rs.corrections()
        assert {c["key"] for c in recorded} == expected
        assert out["corrections_added"] == len(expected) > 0
        assert all(c["source_snapshot_id"] == A_ID for c in recorded)
        states = {c["state"] for c in recorded}
        assert {"superseded", "refuted", "retired", "disputed"} <= states

    def test_second_copy_in_of_the_same_pack_adds_nothing(self, platform) -> None:
        _, rs = platform
        rs.copy_in(PACK_A, A_ID)
        before = rs.corrections_path.read_bytes()
        out = rs.copy_in(PACK_A, A_ID)
        assert out["corrections_added"] == 0
        assert rs.corrections_path.read_bytes() == before
        assert rs.active_id() == A_ID

    def test_an_older_pack_never_removes_a_correction(self, platform) -> None:
        _, rs = platform
        rs.copy_in(PACK_A, A_ID)
        keys_a = {c["key"] for c in rs.corrections()}
        out = rs.copy_in(PACK_B, B_ID)          # the r16-derived pack: older lineage
        assert rs.active_id() == B_ID and out["previous"] == A_ID
        keys_after = {c["key"] for c in rs.corrections()}
        assert keys_a <= keys_after
        # pointing back keeps everything
        rs.activate(A_ID)
        assert rs.active_id() == A_ID
        assert {c["key"] for c in rs.corrections()} == keys_after
        assert sorted(rs.packs()) == sorted([A_ID, B_ID])

    def test_a_second_writer_is_refused(self, platform) -> None:
        _, rs = platform
        rs.copy_in(PACK_A, A_ID)
        other = ResearchStore(rs.dir.parent)
        before = _tree_digest(rs.dir)
        with rs.writer():
            with pytest.raises(ResearchError, match="writer"):
                other.copy_in(PACK_B, B_ID)
            with pytest.raises(ResearchError, match="writer"):
                other.activate(A_ID)
        assert rs.active_id() == A_ID
        assert _tree_digest(rs.dir) == before
        # released: the other writer may proceed
        other.copy_in(PACK_B, B_ID)
        assert rs.active_id() == B_ID


# --------------------------------------------------------------------------- #
# FIRST-SLICE check 5 / §11.2 item 5 — interrupted import, rerun, rollback
# --------------------------------------------------------------------------- #

class TestInterruptedCopyIn:
    def test_stop_between_steps_2_and_3_then_run_again(self, platform, monkeypatch) -> None:
        _, rs = platform
        rs.copy_in(PACK_B, B_ID)                       # the old pack is active
        keys_b = {c["key"] for c in rs.corrections()}

        real = ResearchStore._switch_pointer

        def boom(self, *a, **k):
            raise OSError("power cut between step 2 and step 3")
        monkeypatch.setattr(ResearchStore, "_switch_pointer", boom)
        with pytest.raises(OSError):
            rs.copy_in(PACK_A, A_ID)
        # the old pack is active; the corrections already recorded are readable
        assert rs.active_id() == B_ID
        keys_mid = {c["key"] for c in rs.corrections()}
        pack_a_keys = {c["key"] for c in Pack.from_file(PACK_A).corrections()}
        assert keys_b | pack_a_keys == keys_mid
        # a second run finishes without duplicates
        monkeypatch.setattr(ResearchStore, "_switch_pointer", real)
        out = rs.copy_in(PACK_A, A_ID)
        assert rs.active_id() == A_ID
        assert out["corrections_added"] == 0
        lines = [ln for ln in rs.corrections_path.read_text(encoding="utf-8").splitlines() if ln]
        keys = [json.loads(ln)["key"] for ln in lines]
        assert len(keys) == len(set(keys)) == len(keys_mid)
        # after pointing back, the tools still return the corrections
        rs.activate(B_ID)
        assert rs.active_id() == B_ID
        corrected = next(c for c in rs.corrections() if c["kind"] == "claim")
        out = _call(research_handlers(rs), "research_read", {"ref": corrected["ref"]})
        assert out.is_error is False
        body = json.loads(out.output)
        assert body["snapshot_id"] == B_ID
        assert any(c["key"] == corrected["key"] for c in body["corrections"])

    def test_a_corrupt_corrections_line_is_reported_not_hidden(self, platform) -> None:
        _, rs = platform
        rs.copy_in(PACK_A, A_ID)
        with rs.corrections_path.open("a", encoding="utf-8") as f:
            f.write("{not json\n")
        with pytest.raises(ResearchError, match="corrupt"):
            rs.corrections()


# --------------------------------------------------------------------------- #
# FIRST-SLICE check 3 — the four tools: read-only, labelled, bounded, no workspace
# --------------------------------------------------------------------------- #

class TestTools:
    def test_four_read_only_tools(self, platform) -> None:
        _, rs = platform
        rs.copy_in(PACK_A, A_ID)
        tools = make_research_tools(rs)
        assert [t.spec.name for t in tools] == ["research_search", "research_read",
                                                "research_compare", "research_what_is_built"]
        assert all(t.spec.effect is EffectClass.READ for t in tools)

    def test_every_result_names_the_snapshot_and_its_limits(self, platform) -> None:
        ws_store, rs = platform
        rs.copy_in(PACK_A, A_ID)
        tools = research_handlers(rs)
        before = _tree_digest(rs.dir)
        calls = [("research_search", {"query": "budget caps"}),
                 ("research_read", {"ref": "topic:budgets"}),
                 ("research_compare", {"topic": "budgets"}),
                 ("research_what_is_built", {})]
        for name, args in calls:
            res = _call(tools, name, args)
            assert res.is_error is False, (name, res.output)
            body = json.loads(res.output)
            assert body["snapshot_id"] == A_ID and body["as_of"] == "2026-10-03"
            assert body["limitations"], name
            assert str(ws_store.root) not in res.output            # no workspace leak
            assert len(res.output.encode("utf-8")) <= research_limits.RESEARCH_TOOL_RESULT_MAX_BYTES + 400
        assert _tree_digest(rs.dir) == before                      # nothing written

    def test_search_puts_the_named_topic_card_first(self, platform) -> None:
        _, rs = platform
        rs.copy_in(PACK_A, A_ID)
        body = json.loads(_call(research_handlers(rs), "research_search",
                                {"query": "budgets: one governor checks every cap"}).output)
        assert body["named"]["topics"] == ["budgets"]
        assert body["hits"][0]["ref"] == "topic:budgets"
        assert any(h["kind"] == "claim" and h["topic"] == "budgets" for h in body["hits"])
        # a claim hit carries the labels the pack has, and names the ones it lacks
        claim = next(h for h in body["hits"] if h["kind"] == "claim")
        assert claim["evidence"] and claim["review"]
        assert claim["reviewer"] == "not stated"

    def test_search_filters_and_history(self, platform) -> None:
        _, rs = platform
        rs.copy_in(PACK_A, A_ID)
        tools = research_handlers(rs)
        cur = json.loads(_call(tools, "research_search",
                               {"query": "budget", "kind": "claim", "limit": 30}).output)
        assert all(h["kind"] == "claim" for h in cur["hits"])
        assert all(h["status"] not in ("superseded", "refuted", "retired") for h in cur["hits"])
        hist = json.loads(_call(tools, "research_search",
                                {"query": "budget", "kind": "claim", "limit": 30,
                                 "include_history": True}).output)
        assert hist["total"] >= cur["total"]
        per_h = json.loads(_call(tools, "research_search",
                                 {"query": "budget", "harness": "opencode"}).output)
        assert all(h.get("harness") in (None, "opencode") for h in per_h["hits"])
        assert len(json.dumps(hist).encode("utf-8")) <= research_limits.RESEARCH_TOOL_RESULT_MAX_BYTES

    def test_read_topic_recommendation_claim_harness(self, platform) -> None:
        _, rs = platform
        rs.copy_in(PACK_A, A_ID)
        tools = research_handlers(rs)
        topic = json.loads(_call(tools, "research_read", {"ref": "topic:budgets"}).output)
        assert topic["kind"] == "topic"
        assert [p["id"] for p in topic["proposals"]] == ["budgets.R1", "budgets.R2",
                                                         "budgets.R3", "budgets.R4"]
        assert all(p["needs_review"] == "not stated" for p in topic["proposals"])
        assert all(r["tests"] == "not stated" for r in topic["rules"])
        dial = next(d for d in topic["dials"] if d["name"] == "max_cost_usd")
        assert dial["default"] == "5 usd_per_run"
        assert dial["default_status"] == "not stated" and dial["references"] == "not stated"
        rec = json.loads(_call(tools, "research_read", {"ref": "rec:budgets.R4"}).output)
        assert rec["kind"] == "recommendation" and rec["id"] == "budgets.R4"
        assert rec["confidence"] == "medium" and rec["basis"] and rec["cites"]
        cid = rec["cites"][0]
        claim = json.loads(_call(tools, "research_read", {"ref": cid}).output)
        assert claim["kind"] == "claim" and claim["ref"] == cid
        assert claim["evidence"] and claim["review"] and claim["reviewer"] == "not stated"
        assert "corrections" in claim
        harness = json.loads(_call(tools, "research_read", {"ref": "harness:opencode"}).output)
        assert harness["kind"] == "harness" and harness["pin"]["sha"]
        bad = _call(tools, "research_read", {"ref": "topic:teleportation"})
        assert bad.is_error is True and "not in snapshot" in bad.output

    def test_a_corrected_claim_reads_as_corrected(self, platform) -> None:
        _, rs = platform
        rs.copy_in(PACK_A, A_ID)
        refuted = next(c for c in rs.corrections() if c["state"] == "refuted")
        body = json.loads(_call(research_handlers(rs), "research_read",
                                {"ref": refuted["ref"]}).output)
        assert body["current"] is False
        assert [c["state"] for c in body["corrections"]] == ["refuted"] or \
            "refuted" in {c["state"] for c in body["corrections"]}

    def test_compare_shows_each_rule_per_harness_with_claims(self, platform) -> None:
        _, rs = platform
        rs.copy_in(PACK_A, A_ID)
        body = json.loads(_call(research_handlers(rs), "research_compare",
                                {"topic": "budgets", "harnesses": "opencode, hermes-agent, nope"}).output)
        assert body["harnesses"] == ["hermes-agent", "opencode"]
        assert body["not_in_topic"] == ["nope"]
        c5 = next(r for r in body["rules"] if r["id"] == "C5")
        assert set(c5["cells"]) == {"hermes-agent", "opencode"}
        assert all(cell["mark"] for cells in c5["cells"].values() for cell in cells)

    def test_what_is_built_lists_the_engine_truth(self, platform) -> None:
        _, rs = platform
        rs.copy_in(PACK_A, A_ID)
        body = json.loads(_call(research_handlers(rs), "research_what_is_built", {}).output)
        assert body["engine"]["version"] == agentogami.__version__
        assert re.fullmatch(r"[0-9a-f]{40}|unknown", body["engine"]["commit"])
        assert "budgets" in body["always_on"]
        assert "subagents" in body["optional"]["built"]
        assert "perception_grounding" in body["optional"]["declared_not_built"]
        assert body["optional"]["host_managed"] == ["proactive_triggers"]
        assert body["archetypes"] == ["assistant", "browser", "coding", "research"]
        assert "extension_hooks" in body["topics_without_card"]
        assert body["active_snapshot_id"] == A_ID

    def test_without_an_active_pack_the_tools_say_so(self, platform) -> None:
        _, rs = platform
        tools = research_handlers(rs)
        for name, args in [("research_search", {"query": "x"}), ("research_read", {"ref": "topic:budgets"}),
                           ("research_compare", {"topic": "budgets"})]:
            res = _call(tools, name, args)
            assert res.is_error is True and "no research pack is active" in res.output
        built = json.loads(_call(tools, "research_what_is_built", {}).output)
        assert built["active_snapshot_id"] is None


# --------------------------------------------------------------------------- #
# FIRST-SLICE check 4 — unknown settings and unavailable compositions refuse
# --------------------------------------------------------------------------- #

class TestResearchBlockInSpec:
    def _spec(self, **research):
        return {"v": 1, "toggles": {}, "research": research}

    def test_shape_is_validated(self) -> None:
        with pytest.raises(BuildSpecError, match="research"):
            resolve({"v": 1, "toggles": {}, "research": "r17"})
        with pytest.raises(BuildSpecError, match="unknown"):
            resolve(self._spec(snapshot_id=A_ID, recommendations=[], pack="r17"))
        with pytest.raises(BuildSpecError, match="snapshot_id"):
            resolve(self._spec(snapshot_id="r17", recommendations=[]))
        with pytest.raises(BuildSpecError, match="recommendation"):
            resolve(self._spec(snapshot_id=A_ID, recommendations=["R1"]))
        with pytest.raises(BuildSpecError, match="recommendation"):
            resolve(self._spec(snapshot_id=A_ID, recommendations="budgets.R1"))

    def test_valid_block_is_normalized(self) -> None:
        out = resolve(self._spec(snapshot_id=A_ID,
                                 recommendations=["budgets.R2", "budgets.R1", "budgets.R2"]))
        assert out["research"] == {"snapshot_id": A_ID,
                                   "recommendations": ["budgets.R1", "budgets.R2"]}
        assert "research" not in resolve({"v": 1, "toggles": {}})


class TestBrainWiring:
    """05.74: the legacy brain tool factory is gone. The brain's research tools are the native declarations of
    `ext/brain/kernel.py` (`brain_tool_names`), and the citation check the legacy propose_spec ran is the pure
    `_check_research_citation` the native proposal destination runs (`ext/brain/proposal.py`). The retired
    `test_v0_pack_is_unchanged_without_research` pinned the legacy factory's per-version tool lists; the native set is pinned by
    `tests/clients/test_brain_client.py::test_brain_tools_have_governed_write_classes`."""

    @staticmethod
    def _cite(rs, spec):
        return _check_research_citation(rs, resolve(_compiled_part(spec)))

    def test_research_adds_the_four_tools(self) -> None:
        from brain import kernel
        names = list(kernel.brain_tool_names())
        for tool in ("research_search", "research_read", "research_compare", "research_what_is_built"):
            assert tool in names

    def test_propose_spec_refuses_a_wrong_snapshot_or_unknown_recommendation(self, platform) -> None:
        _, rs = platform
        rs.copy_in(PACK_A, A_ID)
        stale, _, _ = self._cite(rs, {"v": 1, "toggles": {}, "research": {"snapshot_id": B_ID,
                                                                         "recommendations": ["budgets.R1"]}})
        assert stale.startswith("REFUSED") and A_ID in stale
        unknown, _, _ = self._cite(rs, {"v": 1, "toggles": {}, "research": {"snapshot_id": A_ID,
                                                                           "recommendations": ["budgets.R9"]}})
        assert unknown.startswith("REFUSED") and "budgets.R9" in unknown

    def test_propose_spec_accepts_a_cited_design(self, platform) -> None:
        _, rs = platform
        rs.copy_in(PACK_A, A_ID)
        spec = {"v": 1, "toggles": {"subagents": True},
                "research": {"snapshot_id": A_ID, "recommendations": ["budgets.R4"]}}
        assert self._cite(rs, spec) == ("", "", "")
        assert resolve(_compiled_part(spec))["research"] == {"snapshot_id": A_ID, "recommendations": ["budgets.R4"]}

    def test_a_part_that_is_not_built_is_listed_as_such(self, tmp_path) -> None:
        # check 4: an unavailable composition is refused at proposal time, not at the client's confirm. The refusal is the
        # compiler's ("declared but not built": tests/clients/brain/test_check_spec.py, case card-not-built); the list the
        # brain is told to read is research_what_is_built's
        from agentogami.buildspec_schema import built_status
        assert "perception_grounding" in built_status()["declared_not_built"]
        listed = json.loads(research_handlers(ResearchStore(tmp_path / "platform"))["research_what_is_built"]().output)
        assert listed["optional"]["declared_not_built"] == ["perception_grounding"]
        assert "perception_grounding" not in listed["optional"]["built"]

    def test_prompt_rule_only_when_research_is_present(self) -> None:
        from brain.prompt import render_system_prompt
        sent = ["record_needs", "propose_spec"]        # p8 renders from the sent tools
        v0 = render_system_prompt(stage="understand", tools=sent)
        assert render_system_prompt(stage="understand", research="", tools=sent) == v0
        with_rule = render_system_prompt(stage="understand", research="look it up",
                                         prompt_version="p6")
        assert with_rule.startswith(render_system_prompt(stage="understand",
                                                         prompt_version="p6"))
        assert with_rule.endswith("## Research\nlook it up")
        # p7 and p8: the rule, then the research honesty lines (test_honesty_p7.py)
        p8 = render_system_prompt(stage="understand", research="look it up", tools=sent)
        assert p8.startswith(v0) and "## Research\nlook it up\nWhen you rely" in p8

    @pytest.mark.postgres
    def test_host_detects_the_active_pack_and_adds_rule_and_tools(self, brain_api_db, brain_client, tmp_path) -> None:
        from clients.brain.test_asgi_brain import assert_active_research_wiring
        assert_active_research_wiring(brain_api_db, brain_client, tmp_path)


# --------------------------------------------------------------------------- #
# provenance on each saved spec version (procedure §4 G5; FIRST-SLICE step 3/5)
# --------------------------------------------------------------------------- #

class TestSpecProvenance:
    def test_each_version_records_engine_defaults_and_research(self, platform) -> None:
        ws_store, rs = platform
        rs.copy_in(PACK_A, A_ID)
        ws = ws_store.create()
        spec = resolve({"v": 1, "toggles": {}, "dials": {"max_turns": 20},
                        "research": {"snapshot_id": A_ID, "recommendations": ["budgets.R1"]}})
        n = ws_store.write_spec_version(ws, spec)
        saved = ws_store.spec_version(ws, n)
        assert "provenance" not in saved                 # the confirmed content is untouched
        prov = ws_store.spec_provenance(ws, n)
        assert prov["version"] == n
        assert prov["engine"]["version"] == agentogami.__version__
        assert re.fullmatch(r"[0-9a-f]{40}|unknown", prov["engine"]["commit"])
        assert prov["resolved_defaults"] == {"max_cost_usd": 5.0, "max_wall_clock_s": 900.0,
                                             "max_turns": 20, "window_tokens": 200_000,
                                             "max_tokens_hard": None}
        assert prov["resolved_defaults"] == resolved_defaults(spec)
        r = prov["research"]
        assert r["snapshot_id"] == A_ID and r["active_snapshot_id"] == A_ID
        assert r["recommendations"] == ["budgets.R1"] and r["stale"] is False
        assert r["corrections_known"] == len(rs.corrections()) > 0
        assert isinstance(r["corrected"], list)
        # the client's input is still there, untouched
        assert saved["research"] == spec["research"] and saved["dials"] == {"max_turns": 20}

    def test_a_design_without_research_still_records_provenance(self, platform) -> None:
        ws_store, rs = platform
        ws = ws_store.create()
        n = ws_store.write_spec_version(ws, {"v": 1, "enabled_cards": []})
        prov = ws_store.spec_provenance(ws, n)
        assert prov["research"]["snapshot_id"] is None
        assert prov["research"]["active_snapshot_id"] is None
        assert prov["resolved_defaults"]["max_cost_usd"] == 5.0

    def test_a_stale_draft_is_marked_and_cannot_erase_a_correction(self, platform) -> None:
        ws_store, rs = platform
        rs.copy_in(PACK_B, B_ID)
        rs.copy_in(PACK_A, A_ID)                 # A is active, the draft cites B
        keys = {c["key"] for c in rs.corrections()}
        ws = ws_store.create()
        n = ws_store.write_spec_version(ws, resolve(
            {"v": 1, "toggles": {}, "research": {"snapshot_id": B_ID,
                                                 "recommendations": ["budgets.R1"]}}))
        r = ws_store.spec_provenance(ws, n)["research"]
        assert r["stale"] is True and r["active_snapshot_id"] == A_ID
        assert {c["key"] for c in rs.corrections()} == keys

    def test_a_cited_claim_with_a_correction_is_named(self, platform) -> None:
        ws_store, rs = platform
        data = parse_pack_text(PACK_A.read_text(encoding="utf-8"))
        # refute one claim R1 cites, in a pack of its own (re-derived id)
        cid = data["topics"]["budgets"]["proposals"][0]["cites"][0]
        data["claims"][cid]["status"] = "refuted"
        data["claims"][cid]["review_state"] = "refuted"
        text = _rewrite(data)
        p = rs.dir.parent / "edited.js"
        p.write_text(text, encoding="utf-8")
        sid = parse_pack_text(text)["meta"]["snapshot_id"]
        rs.copy_in(p, sid)
        ws = ws_store.create()
        n = ws_store.write_spec_version(ws, resolve(
            {"v": 1, "toggles": {}, "research": {"snapshot_id": sid,
                                                 "recommendations": ["budgets.R1"]}}))
        r = ws_store.spec_provenance(ws, n)["research"]
        assert {"recommendation": "budgets.R1", "claim": cid, "state": "refuted"} in r["corrected"]

    def test_corrupt_corrections_refuse_a_research_cited_design(self, platform) -> None:
        ws_store, rs = platform
        rs.copy_in(PACK_A, A_ID)
        with rs.corrections_path.open("a", encoding="utf-8") as f:
            f.write("{corrupt\n")
        ws = ws_store.create()
        with pytest.raises(WorkspaceError, match="corrupt"):
            ws_store.write_spec_version(ws, resolve(
                {"v": 1, "toggles": {}, "research": {"snapshot_id": A_ID,
                                                     "recommendations": ["budgets.R1"]}}))
        assert not list((ws_store._find(ws) / "design" / "spec").glob("v*.json"))
        assert not (ws_store._find(ws) / "design" / "spec-provenance").exists()
        with pytest.raises(WorkspaceError, match="no provenance"):
            ws_store.spec_provenance(ws, 1)
        # a design that cites no research is still written, and says what it could not read
        n = ws_store.write_spec_version(ws, {"v": 1, "enabled_cards": []})
        r = ws_store.spec_provenance(ws, n)["research"]
        assert r["corrections_known"] is None and "corrupt" in r["status"]


# --------------------------------------------------------------------------- #
# G6 — the update report: three lists, changes nothing
# --------------------------------------------------------------------------- #

class TestComparePacks:
    def test_real_fixture_pair(self, platform) -> None:
        ws_store, rs = platform
        rs.copy_in(PACK_B, B_ID)
        ws = ws_store.create()
        ws_store.write_spec_version(ws, resolve(
            {"v": 1, "toggles": {}, "research": {"snapshot_id": B_ID,
                                                 "recommendations": ["budgets.R1"]}}))
        other = ws_store.create()
        ws_store.write_spec_version(other, {"v": 1, "enabled_cards": []})
        before = _tree_digest(ws_store.root)
        report = compare_packs(PACK_B, PACK_A, workspaces_root=ws_store.root)
        assert _tree_digest(ws_store.root) == before                  # changes nothing
        assert report["old"]["snapshot_id"] == B_ID and report["new"]["snapshot_id"] == A_ID
        kc = report["knowledge_changes"]
        assert {"topic": "extension_hooks", "field": "status", "from": "draft", "to": "active"} \
            in kc["topics_changed"]
        assert kc["claims"]["added"] == [] and kc["claims"]["removed"] == []
        assert kc["claims"]["status_changed"] == []
        # affected designs: the one that cites the old snapshot, not the other
        refs = [(d["workspace"], d["version"]) for d in report["affected_designs"]]
        assert (ws, 1) in refs and (other, 1) not in refs
        assert report["affected_designs"][0]["why"]

    def test_synthetic_changes_land_in_the_three_lists(self, platform) -> None:
        _, rs = platform
        a = parse_pack_text(PACK_A.read_text(encoding="utf-8"))
        b = json.loads(json.dumps(a))
        t = b["topics"]["budgets"]
        cid = t["proposals"][0]["cites"][0]
        b["claims"][cid]["status"] = "refuted"
        dial = next(d for d in t["dials"] if d["name"] == "max_cost_usd")
        dial["default"], dial["default_text"] = 7, "7 usd_per_run"
        t["proposals"] = [p for p in t["proposals"] if p["id"] != "R4"]
        b["meta"]["snapshot_id"] = derive_snapshot_id(b)
        report = compare_packs(a, b)
        kc = report["knowledge_changes"]
        assert {"claim": cid, "from": "verified", "to": "refuted"} in kc["claims"]["status_changed"]
        assert {"topic": "budgets", "dial": "max_cost_usd", "from": "5 usd_per_run",
                "to": "7 usd_per_run"} in kc["dials_changed"]
        assert "budgets.R4" in kc["recommendations"]["removed"]
        pc = report["proposed_product_changes"]
        assert any(p["card"] == "budgets" and "max_cost_usd" in p["what"]
                   and "REFERENCE-PARAMETERS" in p["action"] for p in pc)
        assert any(p["card"] == "budgets" and "budgets.R4" in p["what"] for p in pc)
        assert all("decision" in p["action"] for p in pc)             # inspectable, never applied
        assert report["affected_designs"] == []                        # no workspaces given


# --------------------------------------------------------------------------- #
# the labelled values (CLAUDE.md rule 3)
# --------------------------------------------------------------------------- #

class TestConfigRows:
    def test_values_and_table_rows(self) -> None:
        assert research_limits.RESEARCH_PACK_MAX_BYTES == 64 * 1024 * 1024        # NET-NEW
        assert research_limits.RESEARCH_TOOL_RESULT_MAX_BYTES == 16 * 1024        # OBSERVED (HE)
        assert research_limits.RESEARCH_SEARCH_LIMIT == 8                          # OBSERVED (HE)
        assert research_limits.RESEARCH_SEARCH_LIMIT_MAX == 30                     # OBSERVED (HE)
        table = (_REPO_ROOT / "docs" / "REFERENCE-PARAMETERS.md").read_text(encoding="utf-8")
        for row in ("research pack size cap", "research tool result cap", "research search limit"):
            assert row in table


# --------------------------------------------------------------------------- #
# the command (one writer, from the shell)
# --------------------------------------------------------------------------- #

class TestCommand:
    def test_copy_in_status_and_report(self, tmp_path) -> None:
        root = tmp_path / "workspaces"
        WorkspaceStore(root)

        def run(*args):
            return subprocess.run([sys.executable, "-m", "brain.ext.research", *args,
                                   "--root", str(root)], capture_output=True, text=True,
                                  cwd=str(_REPO_ROOT), encoding="utf-8")
        out = run("status")
        assert out.returncode == 0 and json.loads(out.stdout)["active_snapshot_id"] is None
        bad = run("copy-in", str(PACK_A), B_ID)
        assert bad.returncode != 0 and "refused" in (bad.stdout + bad.stderr).lower()
        ok = run("copy-in", str(PACK_A), A_ID)
        assert ok.returncode == 0, ok.stderr
        assert json.loads(ok.stdout)["snapshot_id"] == A_ID
        assert json.loads(run("status").stdout)["active_snapshot_id"] == A_ID
        rep = run("report", str(PACK_B), str(PACK_A))
        assert rep.returncode == 0, rep.stderr
        body = json.loads(rep.stdout)
        assert set(body) >= {"knowledge_changes", "proposed_product_changes", "affected_designs"}


# --------------------------------------------------------------------------- #
# Item 5 (owner, 2026-10-04): the 16 KiB cap stays; a larger result is paged —
# "k of n shown", the rest on request. Deterministic, lossless, every page fits.
# --------------------------------------------------------------------------- #

class TestPaging:
    def _pages(self, tools, name, args):
        first = json.loads(_call(tools, name, args).output)
        if "paging" not in first:
            return [first]
        out = [first]
        for p in range(2, first["paging"]["pages"] + 1):
            out.append(json.loads(_call(tools, name, {**args, "page": p}).output))
        return out

    def test_a_record_over_the_cap_comes_in_pages_without_loss(self, platform, monkeypatch) -> None:
        _, rs = platform
        rs.copy_in(PACK_A, A_ID)
        tools = research_handlers(rs)
        # the real cap already pages the full budgets card (that was the owner's
        # item 5); the whole record is read under a cap nothing reaches
        monkeypatch.setattr(research_limits, "RESEARCH_TOOL_RESULT_MAX_BYTES", 1 << 24)
        whole = json.loads(_call(tools, "research_read", {"ref": "topic:budgets"}).output)
        assert "paging" not in whole                     # fits: unchanged shape
        cap = 4500        # above the card's scalars (~2.3 KB) plus its largest item (1.4 KB)
        monkeypatch.setattr(research_limits, "RESEARCH_TOOL_RESULT_MAX_BYTES", cap)
        pages = self._pages(tools, "research_read", {"ref": "topic:budgets"})
        assert len(pages) >= 2
        for i, page in enumerate(pages, 1):
            assert len(json.dumps(page).encode("utf-8")) <= cap
            assert page["paging"]["page"] == i and page["paging"]["pages"] == len(pages)
            assert page["snapshot_id"] == A_ID and page["kind"] == "topic"   # scalars repeat
            for k, text in page["paging"]["shown"].items():
                shown, _, total = text.partition(" of ")
                assert total.endswith(" shown") and len(page[k]) == int(shown)
                assert int(total[:-6]) == len(whole[k])
            assert (page["paging"]["next"] is None) == (i == len(pages))
            if i < len(pages):
                assert "research_read" in page["paging"]["next"] and f"page={i + 1}" in page["paging"]["next"]
            assert any("Page" in lim for lim in page["limitations"])
        # lossless: every list, concatenated across pages in order, is the whole record
        for k, v in whole.items():
            if isinstance(v, list) and k != "limitations":
                assert sum((p[k] for p in pages), []) == v, k
        # deterministic: the same call cuts the same pages
        assert self._pages(tools, "research_read", {"ref": "topic:budgets"}) == pages

    def test_search_and_compare_page_too(self, platform, monkeypatch) -> None:
        _, rs = platform
        rs.copy_in(PACK_A, A_ID)
        tools = research_handlers(rs)
        monkeypatch.setattr(research_limits, "RESEARCH_TOOL_RESULT_MAX_BYTES", 1 << 24)
        whole_hits = json.loads(_call(tools, "research_search",
                                      {"query": "budget", "limit": 30}).output)["hits"]
        whole_cmp = json.loads(_call(tools, "research_compare", {"topic": "budgets"}).output)
        assert "paging" not in whole_cmp
        # above the compare scalars (~1.2 KB with limits and paging) plus the largest dial (2.7 KB)
        monkeypatch.setattr(research_limits, "RESEARCH_TOOL_RESULT_MAX_BYTES", 4500)
        hits = self._pages(tools, "research_search", {"query": "budget", "limit": 30})
        assert len(hits) >= 2 and sum((p["hits"] for p in hits), []) == whole_hits
        cmp_pages = self._pages(tools, "research_compare", {"topic": "budgets"})
        assert len(cmp_pages) >= 2
        for k in ("rules", "dials", "approaches", "harnesses"):
            assert sum((p[k] for p in cmp_pages), []) == whole_cmp[k], k
        for p in hits + cmp_pages:
            assert len(json.dumps(p).encode("utf-8")) <= 4500

    def test_an_item_larger_than_the_cap_is_clipped_inside_never_dropped(self, platform, monkeypatch) -> None:
        _, rs = platform
        rs.copy_in(PACK_A, A_ID)
        tools = research_handlers(rs)
        monkeypatch.setattr(research_limits, "RESEARCH_TOOL_RESULT_MAX_BYTES", 1 << 24)
        whole = json.loads(_call(tools, "research_compare", {"topic": "budgets"}).output)
        cap = 1500                 # below the largest rule row (2.4 KB) and dial (2.7 KB)
        monkeypatch.setattr(research_limits, "RESEARCH_TOOL_RESULT_MAX_BYTES", cap)
        pages = self._pages(tools, "research_compare", {"topic": "budgets"})
        clipped = [p for p in pages if "clipped" in p["paging"]]
        assert clipped, "a row larger than the cap must land on its own page, clipped"
        for p in pages:
            assert len(json.dumps(p).encode("utf-8")) <= cap
            for k, text in p["paging"]["shown"].items():
                assert len(p[k]) == int(text.split(" ")[0])        # shown == present, always
        for k in ("rules", "dials", "approaches", "harnesses"):
            got = sum((p[k] for p in pages), [])
            assert len(got) == len(whole[k]), k                    # nothing dropped
            assert [(e.get("id"), e.get("name")) for e in got if isinstance(e, dict)] == \
                   [(e.get("id"), e.get("name")) for e in whole[k] if isinstance(e, dict)]  # same items, in order
        assert any("clipped" in lim for p in clipped for lim in p["limitations"])

    @pytest.mark.slow  # 00.9: 6.0 s in the full run's --durations (threshold 3 s)
    def test_every_page_fits_the_cap_with_its_clip_note(self, platform, monkeypatch) -> None:
        """Ratchet (pass 4): the clip note was added after the fit check, so a
        clipped page could exceed the cap by the note's length (on cc0ddfb a read
        page went up to 294 bytes over at caps to 4.45 KB, compare to 3.65 KB).
        Sweep the cap from each tool's floor — the page's own scalars clipped
        to their 120-character floor, ~2.55 KB for the budgets read, ~1.35 KB
        for its compare: every page fits, and nothing is dropped."""
        _, rs = platform
        rs.copy_in(PACK_A, A_ID)
        tools = research_handlers(rs)
        monkeypatch.setattr(research_limits, "RESEARCH_TOOL_RESULT_MAX_BYTES", 1 << 24)
        whole_read = json.loads(_call(tools, "research_read", {"ref": "topic:budgets"}).output)
        whole_cmp = json.loads(_call(tools, "research_compare", {"topic": "budgets"}).output)
        saw_clip = False
        for name, args, whole, floor in (
                ("research_read", {"ref": "topic:budgets"}, whole_read, 2600),
                ("research_compare", {"topic": "budgets"}, whole_cmp, 1400)):
            for cap in range(floor, 6001, 150):
                monkeypatch.setattr(research_limits, "RESEARCH_TOOL_RESULT_MAX_BYTES", cap)
                pages = self._pages(tools, name, args)
                for p in pages:
                    assert len(json.dumps(p).encode("utf-8")) <= cap, (name, cap)
                    saw_clip = saw_clip or "clipped" in p.get("paging", {})
                for k, v in whole.items():
                    if isinstance(v, list) and k != "limitations":
                        assert len(sum((p[k] for p in pages), [])) == len(v), (name, cap, k)
        assert saw_clip, "the sweep must reach a cap that clips an item"

    def test_a_page_outside_the_result_is_refused(self, platform, monkeypatch) -> None:
        _, rs = platform
        rs.copy_in(PACK_A, A_ID)
        tools = research_handlers(rs)
        monkeypatch.setattr(research_limits, "RESEARCH_TOOL_RESULT_MAX_BYTES", 1 << 24)
        too_far = _call(tools, "research_read", {"ref": "topic:budgets", "page": 7})
        assert too_far.is_error and "out of range" in too_far.output and "1 page" in too_far.output
        monkeypatch.setattr(research_limits, "RESEARCH_TOOL_RESULT_MAX_BYTES", 3000)
        n = json.loads(_call(tools, "research_read", {"ref": "topic:budgets"}).output)["paging"]["pages"]
        beyond = _call(tools, "research_read", {"ref": "topic:budgets", "page": n + 1})
        assert beyond.is_error and f"{n} pages" in beyond.output
        for bad in (0, -1, "two"):
            res = _call(tools, "research_read", {"ref": "topic:budgets", "page": bad})
            assert res.is_error, bad


# --------------------------------------------------------------------------- #
# Item 7 (owner, 2026-10-04): a design citing no research is accepted as
# provisional, clearly labelled, and the gap is logged. Never refused.
# --------------------------------------------------------------------------- #

class TestProvisionalDesigns:
    """The pure check the native proposal runs (`_check_research_citation`: `(refusal, note, gap)`); the proposal records
    `provisional` and `gap` beside the hash (`ext/brain/proposal.py`)."""

    @staticmethod
    def _cite(rs, spec):
        return _check_research_citation(rs, resolve(_compiled_part(spec)))

    def test_no_research_cited_is_accepted_labelled_and_logged(self, platform) -> None:
        _, rs = platform
        rs.copy_in(PACK_A, A_ID)
        refusal, note, gap = self._cite(rs, {"v": 1, "toggles": {}})
        assert refusal == "" and note.startswith(" PROVISIONAL: no research cited")
        assert gap == "no research cited"
        assert "research" not in resolve({"v": 1, "toggles": {}})      # the spec itself is untouched

    def test_no_active_pack_is_provisional_too(self, platform) -> None:
        _, rs = platform                                  # nothing copied in
        refusal, note, gap = self._cite(rs, {"v": 1, "toggles": {}})
        assert refusal == "" and "no research pack is active" in note
        assert gap == "no research pack is active on this platform"

    def test_an_unreadable_pack_never_refuses_an_uncited_design(self, platform) -> None:
        _, rs = platform
        rs.copy_in(PACK_A, A_ID)
        rs.pointer_path.write_text("{not json", encoding="utf-8")
        refusal, note, gap = self._cite(rs, {"v": 1, "toggles": {}})
        assert refusal == "" and note.startswith(" PROVISIONAL") and "cannot be read" in note
        assert "cannot be read" in gap
        # citing research while the pack is unreadable is still refused (unchanged)
        cited, _, _ = self._cite(rs, {"v": 1, "toggles": {}, "research": {"snapshot_id": A_ID,
                                                                         "recommendations": []}})
        assert cited.startswith("REFUSED")

    def test_a_cited_design_is_not_provisional(self, platform) -> None:
        _, rs = platform
        rs.copy_in(PACK_A, A_ID)
        assert self._cite(rs, {"v": 1, "toggles": {}, "research": {"snapshot_id": A_ID,
                                                                  "recommendations": ["budgets.R4"]}}) == ("", "", "")


# --------------------------------------------------------------------------- #
# Item 10 (owner, 2026-10-04): a torn last line of corrections.jsonl (no newline,
# e.g. after a crash) is dropped on read and re-added by the next copy-in,
# instead of blocking every read. A corrupt complete line still blocks.
# --------------------------------------------------------------------------- #

class TestTornCorrectionsTail:
    def _tear_last_record(self, rs) -> tuple[int, str]:
        raw = rs.corrections_path.read_text(encoding="utf-8")
        lines = raw.rstrip("\n").split("\n")
        last = lines[-1]
        torn = "\n".join(lines[:-1]) + "\n" + last[: len(last) // 2]    # cut mid-record, no newline
        rs.corrections_path.write_text(torn, encoding="utf-8", newline="")
        return len(lines), json.loads(last)["key"]

    def test_torn_tail_is_dropped_on_read_and_readded_by_the_next_copy_in(self, platform) -> None:
        _, rs = platform
        rs.copy_in(PACK_B, B_ID)
        n, lost_key = self._tear_last_record(rs)
        records = rs.corrections()                              # no raise
        assert len(records) == n - 1 and lost_key not in {r["key"] for r in records}
        assert rs.status()["corrections"] == {"count": n - 1, "readable": True, "tail": "torn"}
        # the read-only tools keep answering
        res = _call(research_handlers(rs), "research_read", {"ref": "topic:budgets"})
        assert res.is_error is False
        # the next copy-in (a rerun of the same pack here) repairs the tail and re-adds the record
        out = rs.copy_in(PACK_B, B_ID)
        assert out["corrections_added"] == 1
        raw = rs.corrections_path.read_text(encoding="utf-8")
        assert raw.endswith("\n") and all(json.loads(l) for l in raw.splitlines())
        keys = [r["key"] for r in rs.corrections()]
        assert len(keys) == n and len(set(keys)) == n and lost_key in keys
        assert rs.status()["corrections"]["tail"] == "clean"

    def test_unterminated_whole_record_is_kept_and_terminated(self, platform) -> None:
        _, rs = platform
        rs.copy_in(PACK_B, B_ID)
        raw = rs.corrections_path.read_text(encoding="utf-8")
        rs.corrections_path.write_text(raw.rstrip("\n"), encoding="utf-8", newline="")
        n = len(raw.splitlines())
        assert len(rs.corrections()) == n                         # the record is whole: kept
        assert rs.status()["corrections"]["tail"] == "unterminated"
        assert rs.copy_in(PACK_B, B_ID)["corrections_added"] == 0  # nothing to re-add
        fixed = rs.corrections_path.read_text(encoding="utf-8")
        assert fixed.endswith("\n") and len(fixed.splitlines()) == n
        assert rs.status()["corrections"]["tail"] == "clean"

    def test_a_corrupt_complete_line_still_blocks(self, platform) -> None:
        _, rs = platform
        rs.copy_in(PACK_B, B_ID)
        raw = rs.corrections_path.read_text(encoding="utf-8")
        lines = raw.splitlines()
        # a corrupt line in the middle, newline-terminated
        middle = "\n".join(lines[:1] + ["{half a record"] + lines[1:]) + "\n"
        rs.corrections_path.write_text(middle, encoding="utf-8", newline="")
        with pytest.raises(ResearchError, match="corrupt corrections history: line 2"):
            rs.corrections()
        # a corrupt LAST line that was fully written (has its newline) is corruption, not a tear
        rs.corrections_path.write_text("\n".join(lines) + "\n{half a record\n", encoding="utf-8", newline="")
        with pytest.raises(ResearchError, match="corrupt corrections history"):
            rs.corrections()
        assert rs.status()["corrections"]["readable"] is False
        with pytest.raises(ResearchError, match="corrupt"):
            rs.copy_in(PACK_A, A_ID)                             # no consequential write on a corrupt history
