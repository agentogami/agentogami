"""05.72 / 05.12: the product reads that returned plain dicts now have response models, and a model never changes the wire.

Every producer below is the real one (Vault.list_secrets, scaffold.list_scaffolded, buildspec_schema.resolve and
spec_diff, WorkspaceStore). The routes use `response_model_exclude_unset=True`, so what leaves the host is the model's
dump of the dict it was given: this test pins that dump to the dict, key for key and in order, and pins what the model
refuses.
"""
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from agentogami.buildspec_schema import resolve, spec_diff
from brain.ext.scaffold import list_scaffolded, scaffold_tool
from brain.ext.vault import DevSealer, Vault
from brain.ext.workspace import WorkspaceStore
from agentogami.hosts.product_wire import (
    ConnectionVerdict, CurrentSpec, ScaffoldedToolList, SpecDiff, SpecDiffIds, SpecVersion, VaultSecretList)


def sent(model, payload: dict) -> dict:
    """What the route sends: the payload through the model, by alias, only the keys it had."""
    return model.model_validate(payload).model_dump(mode="json", by_alias=True, exclude_unset=True)


def same_bytes(model, payload: dict) -> None:
    """Closed shapes: the very same JSON text."""
    assert json.dumps(sent(model, payload)) == json.dumps(payload)


def same_wire(model, payload: dict) -> None:
    """Open shapes (a spec or a report read from a file, with keys the model does not name): the same keys and
    values. The named keys are written first, so only the order of the keys inside the object can differ."""
    assert sent(model, payload) == payload


_MANIFEST = {"name": "t", "version": 1, "purpose": "p", "side_effects": False, "secret_refs": [], "egress": [],
             "dependencies": [], "reads": [], "writes": [], "traces_to": ["S1"]}
_CODE = "def run(ctx):\n    return 1\n"
_TESTS = "def test_happy():\n    assert callable(run)\n\ndef test_bad():\n    assert True\n\n# idempotency: read-only\n"


def test_vault_listing_keeps_its_keys(tmp_path: Path) -> None:
    vault = Vault(tmp_path / "vault.sqlite", DevSealer("test-master-key"))
    vault.store_secret("ws_0123456789ab", "crm", "s3cret-value", kind="api_key", scopes=("read",),
                       destination="https://crm.example/api")
    vault.store_secret("ws_0123456789ab", "db", "sqlite:///x.db", kind="db_dsn")
    vault.record_test("ws_0123456789ab", "crm", ok=False, error="boom")
    listing = {"secrets": vault.list_secrets("ws_0123456789ab")}
    assert listing["secrets"][0]["last_test"]["ok"] is False and listing["secrets"][1]["destination"] is None
    same_bytes(VaultSecretList, listing)
    assert "s3cret-value" not in json.dumps(sent(VaultSecretList, listing))


def test_scaffolded_tools_keep_their_keys_with_and_without_a_report(tmp_path: Path) -> None:
    store = WorkspaceStore(tmp_path / "ws")
    ws = store.create()
    scaffold_tool(store, ws, "t", _CODE, _TESTS, _MANIFEST)
    first = {"tools": list_scaffolded(store, ws)}
    assert first["tools"][0]["sandbox_report"] is None and first["tools"][0]["code_diff"] is None
    same_bytes(ScaffoldedToolList, first)
    store.write_sandbox_report(ws, "t", 1, {"ok": False, "exit_code": 1, "stdout": "", "stderr": "boom",
                                            "timed_out": False, "op_id": "op-1"})
    second = {"tools": list_scaffolded(store, ws)}
    assert second["tools"][0]["sandbox_report"]["op_id"] == "op-1"   # engine extras pass through
    same_wire(ScaffoldedToolList, second)
    scaffold_tool(store, ws, "t", _CODE + "# v2\n", _TESTS, {**_MANIFEST, "version": 2})
    third = {"tools": list_scaffolded(store, ws)}
    assert third["tools"][0]["versions"] == [1, 2] and third["tools"][0]["code_diff"]
    same_bytes(ScaffoldedToolList, third)


def test_specs_and_diffs_keep_their_keys(tmp_path: Path) -> None:
    store = WorkspaceStore(tmp_path / "ws")
    ws = store.create()
    old, new = resolve({"v": 1, "toggles": {}}), resolve({"v": 1, "toggles": {}, "dials": {"max_turns": 3}})
    store.write_spec_version(ws, old)
    store.set_current(ws, 1, reason="build")
    store.write_spec_diff(ws, 1, 2, spec_diff(old, new, evidence={"driven_by": "event-1"}))
    same_wire(CurrentSpec, {"resolved": store.current_spec(ws), "version": 1})
    same_bytes(CurrentSpec, {"resolved": None, "version": None})
    same_wire(SpecVersion, {"resolved": store.spec_version(ws, 1)})
    same_bytes(SpecDiffIds, {"diffs": store.list_spec_diffs(ws)})
    diff = store.spec_diff(ws, 1, 2)
    same_bytes(SpecDiff, diff)
    assert sent(SpecDiff, diff)["dials"]["changed"] == [{"key": "max_turns", "from": None, "to": 3}]
    assert list(sent(SpecDiff, diff))[:3] == ["from", "to", "schema"]


def test_a_resolved_spec_keeps_keys_the_model_does_not_name() -> None:
    resolved = {**resolve({"v": 1, "toggles": {}}), "registered_tools": [{"name": "t"}], "memory_path": "m"}
    same_wire(CurrentSpec, {"resolved": resolved, "version": 3})


def test_connection_verdict_keeps_its_keys() -> None:
    verdict = {"ok": False, "name": "crm", "kind": "api_key", "error": "HTTP 401", "event_id": "e1"}
    same_bytes(ConnectionVerdict, verdict)


@pytest.mark.parametrize(("model", "payload"), [
    (VaultSecretList, {"secrets": [{"name": "crm"}]}),
    (ScaffoldedToolList, {"tools": [{"name": "t", "version": 1}]}),
    (CurrentSpec, {"resolved": {"v": 1}, "version": 1}),
    (SpecDiff, {"from": 1, "to": 2}),
    (ConnectionVerdict, {"ok": True}),
])
def test_a_partial_answer_is_refused_not_sent(model, payload) -> None:
    with pytest.raises(ValidationError):
        model.model_validate(payload)
