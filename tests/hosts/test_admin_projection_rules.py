"""The operator's fixed read-only projections: what they show and what they never disclose (moved from
tests/test_admin_read_contract.py, test_admin_safe_transcript.py and test_p3_phase6_admin.py, 05.73).

`hosts/admin_projection.py` builds the operator's workspace detail (fixed documents, spec and provenance, eval summary,
vault metadata, tools, feedback) and the safe transcript (tool payloads withheld, registered secrets redacted). The legacy `/v1/admin/*`
routes that served it are deleted with `ext/server.py`; the native routes are `/api/admin/*` (`hosts/product_admin.py`, tests in
tests/hosts/test_product_admin_detail.py and test_admin_kernel_reads.py). The disclosure rules are the product's and are
pinned here directly on the projection functions, over a real `WorkspaceStore` and `Vault`, with canaries that must appear in no
output. The legacy tenants aggregator, the inbox and the early-response HTTP cases retire with the server (twins:
tests/hosts/test_admin_kernel_reads.py, test_workspace_events.py, test_api.py)."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import agentogami
from brain.ext.vault import DevSealer, Vault
from brain.ext.workspace import WorkspaceStore
from agentogami.hosts.admin_projection import _admin_safe_transcript, _admin_workspace_detail
from agentogami.kernel.events.redact import discard_secret_value, register_secret_value

_VAULT_CANARY = "admin-vault-value-cnry-93cb"
_SENSITIVE_EVAL_CANARY = "admin-sensitive-eval-cnry-b5ed"
_NORMAL_TRACE_CANARY = "admin-normal-judge-trace-cnry-c6fe"
_TOOL_CANARY = "admin-tool-secret-cnry-d70f"
_PRIVATE_FILE_CANARY = "admin-private-file-cnry-f921"
_FAULT_CANARY = "admin-raw-fault-cnry-1b43"
_ALL_PRIVATE = (_VAULT_CANARY, _SENSITIVE_EVAL_CANARY, _NORMAL_TRACE_CANARY, _TOOL_CANARY, _PRIVATE_FILE_CANARY)

_FIXED_DOCUMENTS = ("progress-briefing.md", "decision-log.md", "needs/user-needs.md", "needs/client-business.md",
                    "resources/knowledge-manifest.md", "connections.md", "design/system-prompt.md", "design/proposed-spec.json",
                    "project/notes.json")
_SAFE_DOCUMENT_CONTENT = {
    "progress-briefing.md": "Current progress is safe for operators.\n",
    "decision-log.md": "# Decisions\n\nInitial safe decision.\n",
    "needs/user-needs.md": "[S1] Provide a safe operator projection.\n",
    "needs/client-business.md": "Safe example business context.\n",
    "resources/knowledge-manifest.md": "# Safe knowledge manifest\n",
    "connections.md": "# Connections\n\nMetadata only.\n",
    "design/system-prompt.md": "You are the safe example agent.\n",
    "design/proposed-spec.json": json.dumps({"v": 1, "toggles": {}}),
    "project/notes.json": '{"next_id": 1, "now": "Next: a safe plan for operators.", "schema": 1, "why": []}\n',   # RF-22
}


def _write_sensitive_tool(store: WorkspaceStore, ws_id: str, *, secret_ref: str) -> None:
    base = "tools/sensitive_probe/v1"
    manifest = {"name": "sensitive_probe", "version": 1, "purpose": "Exercise a redacted operator projection",
                "side_effects": False, "secret_refs": [secret_ref], "egress": ["api.example.test"], "dependencies": [],
                "reads": [], "writes": [], "traces_to": ["S1"]}
    store.write_file(ws_id, f"{base}/manifest.json", json.dumps(manifest), "tools")
    store.write_file(ws_id, f"{base}/tool.py", f"def run(ctx):\n    return {_TOOL_CANARY!r}\n", "tools")
    store.write_file(ws_id, f"{base}/test_tool.py", f"def test_secret_never_crosses_admin():\n    assert {_TOOL_CANARY!r}\n", "tools")


def _install_eval(store: WorkspaceStore, ws_id: str, spec_version: int) -> str:
    normal_id = store.append_golden_case(ws_id, {"kind": "answer", "input": "normal operator-safe prompt",
        "expected": {"answer": "normal safe answer"}, "difficulty": "easy", "privacy": "normal"},
        approved_by="ev_admin_contract_normal")
    sensitive_id = store.append_golden_case(ws_id, {"kind": "answer", "input": f"restricted input {_SENSITIVE_EVAL_CANARY}",
        "expected": {"answer": _SENSITIVE_EVAL_CANARY}, "difficulty": "hard", "privacy": "sensitive"},
        approved_by="ev_admin_contract_sensitive")
    report = {"schema": 1, "workspace_id": ws_id, "spec_version": spec_version, "baseline_version": None,
              "golden_set_rev": "sha256:admin-contract", "at": "2026-07-13T12:00:00Z",
              "judge": {"model": "test/admin-contract-judge", "calibrated": False, "sample_count": 3},
              "cases": [
                  {"id": normal_id, "result": "failed", "baseline": "passed", "judge_ref": "sha256:normal",
                   "judge_trace": {"provider_payload": _NORMAL_TRACE_CANARY}},
                  {"id": sensitive_id, "result": "passed", "baseline": "failed", "judge_ref": "sha256:sensitive",
                   "judge_trace": {"provider_payload": _SENSITIVE_EVAL_CANARY}}],
              "totals": {"passed": 1, "failed": 1, "ungraded": 0, "of": 2},
              "still_failing": [normal_id], "regressions": [normal_id]}
    return store.write_eval_report(ws_id, report)


@pytest.fixture()
def rig(tmp_path: Path):
    store = WorkspaceStore(tmp_path / "workspaces")
    ws_id = store.create("acct-a")
    vault = Vault(tmp_path / "platform" / "vault.sqlite3", DevSealer("admin-read-contract-vault-key"), workspaces_root=store.root)
    secret_ref = vault.store_secret(ws_id, "operator-test-key", _VAULT_CANARY, kind="api_key")
    register_secret_value(_TOOL_CANARY)
    resolved = {"v": 1, "toggles": {}, "system_prompt": "safe tenant prompt"}
    from agentogami.buildspec_schema import resolve
    resolved = resolve(resolved)
    version = store.write_spec_version(ws_id, resolved)
    store.set_current(ws_id, version, reason="build")
    for rel, content in _SAFE_DOCUMENT_CONTENT.items():
        if rel.startswith("project/"):    # RF-22: engine-owned, written only by update_project's governed writer
            store._proposal_replace(store._proposal_path(ws_id, rel), content)
            continue
        store.write_file(ws_id, rel, content, "tools" if rel.startswith("resources/") else "brain")
    _write_sensitive_tool(store, ws_id, secret_ref=secret_ref)
    report_ref = _install_eval(store, ws_id, version)
    store.record_feedback(ws_id, rating="down", comment="A safe, quoted feedback item.")
    store.write_file(ws_id, "private-operator-notes.txt", _PRIVATE_FILE_CANARY, "brain")
    store.write_file(ws_id, "resources/db-samples/approved.json", json.dumps({"rows": [{"value": _PRIVATE_FILE_CANARY}]}), "tools")
    yield {"store": store, "vault": vault, "ws": ws_id, "version": version, "resolved": store.spec_version(ws_id, version),
           "report_ref": report_ref, "root": store.root / "acct-a" / ws_id}
    discard_secret_value(_TOOL_CANARY)


def _detail(rig) -> dict:
    return _admin_workspace_detail(None, rig["store"], rig["ws"], vault=rig["vault"])


def _available(body: dict, name: str) -> dict:
    section = body[name]
    assert set(section) == {"state", "data"} and section["state"] == "available" and section["data"] is not None
    return section["data"]


def test_detail_uses_exact_fixed_wire_and_excludes_every_private_canary(rig) -> None:
    body = _detail(rig)
    assert set(body) == {"schema", "workspace_id", "status", "documents", "spec", "usage", "eval", "vault", "tools", "feedback"}
    assert body["schema"] == 1 and body["workspace_id"] == rig["ws"] and body["status"]["workspace_id"] == rig["ws"]
    documents = body["documents"]
    assert [item["path"] for item in documents] == list(_FIXED_DOCUMENTS)
    for item in documents:
        assert set(item) == {"path", "state", "content"} and item["state"] == "available"
        assert item["content"] == _SAFE_DOCUMENT_CONTENT[item["path"]]
    spec = _available(body, "spec")
    assert set(spec) == {"current", "diffs", "buildspec", "provenance"}
    assert spec["current"] == {"resolved": rig["resolved"], "version": rig["version"]}
    assert spec["buildspec"]["resident"] is False and spec["buildspec"]["source"] == "durable_current"
    stamp = rig["store"].spec_provenance(rig["ws"], rig["version"])
    assert spec["provenance"] == {"state": "available", "data": stamp}
    assert stamp["version"] == rig["version"] and stamp["engine"]["version"] == agentogami.__version__
    assert stamp["research"]["snapshot_id"] is None
    assert set(stamp["resolved_defaults"]) == {"max_cost_usd", "max_wall_clock_s", "max_turns", "window_tokens", "max_tokens_hard"}
    evaluation = _available(body, "eval")
    assert evaluation["report_ref"] == rig["report_ref"] and evaluation["normal_only"] is True
    assert evaluation["totals"] == {"passed": 0, "failed": 1, "ungraded": 0, "of": 1}
    assert evaluation["still_failing_count"] == 1 and evaluation["regression_count"] == 1
    assert "cases" not in evaluation and "still_failing" not in evaluation
    vault = _available(body, "vault")
    assert vault["configured"] is True and len(vault["secrets"]) == 1
    assert vault["secrets"][0]["name"] == "operator-test-key"
    assert "value" not in vault["secrets"][0] and "sealed" not in vault["secrets"][0]
    assert len(_available(body, "tools")["tools"]) == 1
    _available(body, "feedback")
    assert "transcript" not in body
    encoded = json.dumps(body)
    for canary in _ALL_PRIVATE:
        assert canary not in encoded, canary


def test_the_projection_never_repairs_a_rebuildable_eval_file(rig) -> None:
    calibration = rig["root"] / "eval" / "judge-calibration.jsonl"
    calibration.parent.mkdir(parents=True, exist_ok=True)
    calibration.write_text("{not json\n", encoding="utf-8")
    before = calibration.read_bytes()
    _detail(rig)
    assert calibration.read_bytes() == before, "an admin read rewrote a malformed calibration file"


def test_detail_status_uses_fixed_projection_and_drops_unknown_fields(rig) -> None:
    status_path = rig["root"] / "status.json"
    status = json.loads(status_path.read_text(encoding="utf-8"))
    status["unexpected_private"] = {"raw_status_canary": _PRIVATE_FILE_CANARY}
    status_path.write_text(json.dumps(status), encoding="utf-8")
    body = _detail(rig)
    assert "unexpected_private" not in body["status"]
    assert _PRIVATE_FILE_CANARY not in json.dumps(body)


@pytest.mark.parametrize("broken", ("spec", "eval", "vault", "tools", "feedback"))
def test_detail_isolates_each_corrupt_section_and_sanitizes_reason(rig, monkeypatch, broken) -> None:
    def fail(*_args, **_kwargs):
        raise RuntimeError(f"{_FAULT_CANARY}:{broken}")

    store = rig["store"]
    if broken == "spec":
        monkeypatch.setattr(store, "current_spec", fail)
        monkeypatch.setattr(store, "spec_version", fail)
    elif broken == "eval":
        monkeypatch.setattr(store, "eval_reports", fail)
    elif broken == "vault":
        monkeypatch.setattr(rig["vault"], "list_secrets", fail)
    elif broken == "tools":
        report = rig["root"] / "tools" / "sensitive_probe" / "v1" / "sandbox-report.json"
        report.write_text('{"raw": ' + json.dumps(_FAULT_CANARY), encoding="utf-8")
    elif broken == "feedback":
        monkeypatch.setattr(store, "feedback", fail)
    body = _detail(rig)
    failed = body[broken]
    assert set(failed) == {"state", "data", "reason"} and failed["state"] == "unavailable" and failed["data"] is None
    assert isinstance(failed["reason"], str) and 0 < len(failed["reason"]) <= 256 and _FAULT_CANARY not in failed["reason"]
    assert _FAULT_CANARY not in json.dumps(body) and "Traceback" not in json.dumps(body)
    for name in {"spec", "eval", "vault", "tools", "feedback"} - {broken}:
        assert body[name]["state"] == "available", (broken, name, body[name])


def test_one_corrupt_fixed_document_does_not_hide_other_sections(rig, monkeypatch) -> None:
    original = rig["store"].read_file

    def selective(ws: str, rel: str) -> str:
        if ws == rig["ws"] and rel == "decision-log.md":
            raise UnicodeError(_FAULT_CANARY)
        return original(ws, rel)

    monkeypatch.setattr(rig["store"], "read_file", selective)
    body = _detail(rig)
    documents = {item["path"]: item for item in body["documents"]}
    failed = documents["decision-log.md"]
    assert set(failed) == {"path", "state", "reason"} and failed["state"] == "unavailable" and _FAULT_CANARY not in failed["reason"]
    for path in set(_FIXED_DOCUMENTS) - {"decision-log.md"}:
        assert documents[path]["state"] == "available"
    for name in ("spec", "eval", "vault", "tools", "feedback"):
        assert body[name]["state"] == "available"
    assert _FAULT_CANARY not in json.dumps(body)


def test_detail_spec_provenance_is_unavailable_for_a_pre_bridge_version(rig) -> None:
    stamp_path = rig["root"] / "design" / "spec-provenance" / f"v{rig['version']}.json"
    assert stamp_path.is_file()
    stamp_path.unlink()                      # a version written before G5
    spec = _available(_detail(rig), "spec")
    assert spec["provenance"] == {"state": "unavailable", "data": None,
                                  "reason": "no provenance stamp for this spec version (saved before the research bridge)"}
    assert spec["current"] == {"resolved": rig["resolved"], "version": rig["version"]}


def test_detail_spec_provenance_damaged_stamp_fails_only_itself(rig) -> None:
    (rig["root"] / "design" / "spec-provenance" / f"v{rig['version']}.json").write_text("{not json", encoding="utf-8")
    body = _detail(rig)
    spec = _available(body, "spec")
    assert spec["provenance"] == {"state": "unavailable", "data": None, "reason": "provenance stamp is unreadable"}
    assert spec["current"]["resolved"] == rig["resolved"] and "{not json" not in json.dumps(body)


def test_detail_spec_provenance_is_unavailable_without_a_current_version(rig) -> None:
    ws_id = rig["store"].create("acct-a")          # created, never built
    spec = _available(_admin_workspace_detail(None, rig["store"], ws_id, vault=rig["vault"]), "spec")
    assert spec["current"] == {"resolved": None, "version": None}
    assert spec["provenance"] == {"state": "unavailable", "data": None, "reason": "no current spec version"}


def test_detail_spec_provenance_shows_a_filled_corrected_list(rig, tmp_path) -> None:
    """Q3 (the owner's answer to the pass-6 checkpoint, 2026-10-04): the detail displays a design's ``corrected[]`` when a cited claim
    has a correction. TEST FIXTURE ONLY, labelled synthetic: one claim that ``budgets.R1`` cites in the r17 budgets fixture is marked
    refuted in a copy written under this test's own tmp folder, never the platform's research folder."""
    from agentogami.buildspec_schema import resolve
    from brain.ext.research import ResearchStore, derive_snapshot_id, parse_pack_text
    store = rig["store"]
    research_store = ResearchStore(store.root / ".platform")
    fixture = Path(__file__).resolve().parents[1] / "fixtures" / "research" / "pack-r17-budgets.js"
    data = parse_pack_text(fixture.read_text(encoding="utf-8"))
    claim = data["topics"]["budgets"]["proposals"][0]["cites"][0]
    data["claims"][claim]["status"] = "refuted"
    data["claims"][claim]["review_state"] = "refuted"
    data["meta"]["snapshot_id"] = derive_snapshot_id(data)
    synthetic = tmp_path / "TEST-FIXTURE-synthetic-correction.js"
    synthetic.write_text("window.KB = " + json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True) + ";\n",
                         encoding="utf-8")
    snapshot = data["meta"]["snapshot_id"]
    research_store.copy_in(synthetic, snapshot)
    version = store.write_spec_version(rig["ws"], resolve(
        {"v": 1, "toggles": {}, "research": {"snapshot_id": snapshot, "recommendations": ["budgets.R1"]}}))
    store.set_current(rig["ws"], version, reason="build")
    spec = _available(_detail(rig), "spec")
    assert spec["provenance"]["state"] == "available"
    shown = spec["provenance"]["data"]
    assert shown == store.spec_provenance(rig["ws"], version)
    research = shown["research"]
    assert research["snapshot_id"] == snapshot == research["active_snapshot_id"]
    assert research["stale"] is False and research["corrections_known"] >= 1
    assert {"recommendation": "budgets.R1", "claim": claim, "state": "refuted"} in research["corrected"]


# --------------------------------------------------------------------------- #
# the safe transcript: a tool's payload never reaches the operator
# --------------------------------------------------------------------------- #

_SECRET = "admin-transcript-secret-cnry-a4f821"
_ARG, _OUTPUT, _ERROR, _PLAIN, _ROW = ("admin-arg-cnry-118a", "admin-output-cnry-2b03", "admin-error-cnry-399c",
                                       "admin-plain-cnry-4dd5", "admin-row-cnry-5ea7")
_HASH_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


def _tool(name, args, *, output=None, error=None) -> dict:
    return {"kind": "tool", "name": name, "args": args, "output": output, "error": error}


def test_admin_transcript_withholds_every_tool_payload_with_a_hash_and_a_reason() -> None:
    register_secret_value(_SECRET)
    try:
        messages = [
            {"role": "user", "parts": [{"kind": "text", "text": f"ordinary visible text with registered secret {_SECRET}"}]},
            {"role": "assistant", "parts": [
                _tool("sensitive_tool", {"token": _ARG}, output=_OUTPUT),
                _tool("sensitive_tool_error", {"token": _ARG}, error=_ERROR),
                _tool("plain_tool", {"query": _PLAIN}, output=_PLAIN),
                _tool("row_tool", {"table": "customers"}, output=json.dumps({"result": {"rows": [{"email": _ROW}]}})),
            ]},
        ]
        projected = _admin_safe_transcript(messages)
    finally:
        discard_secret_value(_SECRET)
    encoded = json.dumps(projected, sort_keys=True)
    for canary in (_SECRET, _ARG, _OUTPUT, _ERROR, _PLAIN, _ROW):
        assert canary not in encoded, canary
    assert "ordinary visible text with registered secret [REDACTED]" in encoded
    tools = {part["name"]: part for message in projected for part in message["parts"] if part["kind"] == "tool"}
    assert set(tools) == {"sensitive_tool", "sensitive_tool_error", "plain_tool", "row_tool"}
    for name, part in tools.items():
        assert part["args"] == {} and part["output"] is None and part["error"] is None
        withheld = part["admin_withheld"]
        assert set(withheld) == {"reason", "sha256", "bytes", "never_reveal", "reveal_ref"}
        assert _HASH_RE.fullmatch(withheld["sha256"]) and isinstance(withheld["bytes"], int) and withheld["bytes"] > 0
        assert withheld["reveal_ref"] is None and withheld["never_reveal"] is True
        assert withheld["reason"] == ("row_data" if name == "row_tool" else "tool_payload")


def test_admin_visible_text_redacts_registered_secret_split_across_parts() -> None:
    split_secret = "admin-split-secret-cnry-219cab"
    register_secret_value(split_secret)
    try:
        midpoint = len(split_secret) // 2
        projected = _admin_safe_transcript([{"role": "assistant", "parts": [
            {"kind": "text", "text": split_secret[:midpoint]}, {"kind": "text", "text": split_secret[midpoint:]}]}])
    finally:
        discard_secret_value(split_secret)
    encoded = json.dumps(projected)
    assert split_secret not in encoded and split_secret[:midpoint] not in encoded and split_secret[midpoint:] not in encoded
    assert any(part.get("text") == "[REDACTED: cross-part secret]" for message in projected for part in message["parts"])
