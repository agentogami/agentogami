"""The hosted public-v1 BuildSpec rules (HE hosted-tenancy round; moved from tests/test_p3_identity_tenancy.py, 05.73).

`ext/brain/hosted_spec.py` holds the rules a hosted (public) BuildSpec obeys: no platform-owned runtime field (store path, sandbox,
skills roots, memory/plan path, cwd, mcp, rag, tenant, registered tools, dials, helpers), a bounded and valid system prompt,
`code_mode` and `proactive_triggers` refused with a fix the client can follow, and a canonical transcript path inside the
workspace that no symlink can redirect. The legacy `/v1/agents` routes that exposed them are deleted with `ext/server.py`; these
cases call the rules directly, and the workspace half still drives a refused hosted proposal through a real governed build.
The identity-store, standalone-resident and HTTP-framing cases of the old file retire with the server: native identity is the
deploy token table and tenancy is Principal-scoped (05.10; twins in tests/hosts/test_product_routes.py, test_api.py,
test_workspace_events.py and test_native_inbox.py)."""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from agentogami.adapters.secrets import EnvSecretResolver
from agentogami.buildspec_schema import BuildSpecError
from brain import limits
from brain.build import BrainBuildDestination
from brain.hosted_spec import _compile_workspace_proposal, _hosted_public_spec, _workspace_bound_spec
from brain.ext.workspace import WorkspaceStore
from agentogami.kernel.compose import DeploySpec
from agentogami.testing.brain_build import _BindOnlyHost
from agentogami.testing.brain_designer import serving_designer
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async
from agentogami.testing.reference.act import ACT_SECRETS, REQUESTER_TOKEN, REVIEWER_TOKEN
from tests.kernel_builds import kernel_builds  # noqa: F401  (fixture)


def _internal_field_spec(field: str, tmp_path: Path) -> dict:
    target = str(tmp_path / "host-resource")
    extras = {
        "store_path": {"store_path": target},
        "sandbox": {"toggles": {"code_mode": True}, "sandbox": {"tier": "container", "workspace": target}},
        "skills_roots": {"toggles": {"skills": True}, "skills_roots": [target]},
        "skills_user_root": {"toggles": {"skills": True}, "skills_self_authoring": True, "skills_user_root": target},
        "memory_path": {"toggles": {"external_memory": True}, "memory_path": target},
        "plan_path": {"toggles": {"planning_tools": True}, "plan_path": target},
        "cwd": {"cwd": target},
        "mcp": {"toggles": {"mcp_auth": True}, "mcp": {"servers": [{"name": "raw", "kind": "stdio", "command": "python"}]}},
        "rag": {"toggles": {"rag_quality": True},
                "rag": {"hosted_url": "http://127.0.0.1/internal", "api_key": "must-not-enter-runtime"}},
        "tenant": {"tenant": "another-account"},
        "registered_tools": {"registered_tools": [{"name": "raw", "version": 1}]},
        "dials": {"dials": {"max_turns": 1}},
        "subagents": {"toggles": {"subagents": True}, "subagents": [{"name": "raw"}]},
    }
    return {"v": 1, "toggles": {}, **extras[field]}


_INTERNAL_FIELDS = ("store_path", "sandbox", "skills_roots", "skills_user_root", "memory_path", "plan_path", "cwd", "mcp", "rag",
                    "tenant", "registered_tools", "dials", "subagents")


@pytest.mark.parametrize("field", _INTERNAL_FIELDS)
def test_the_public_schema_refuses_every_platform_owned_field_naming_it(tmp_path, field) -> None:
    with pytest.raises(BuildSpecError, match=field):
        _hosted_public_spec(_internal_field_spec(field, tmp_path))


def test_hosted_code_mode_refusal_gives_an_achievable_public_v1_fix() -> None:
    with pytest.raises(BuildSpecError) as refusal:
        _hosted_public_spec({"v": 1, "toggles": {"code_mode": True}})
    text = str(refusal.value)
    assert "unavailable in hosted-public-v1" in text and "remove code_mode" in text
    assert "set sandbox.tier" not in text


def test_hosted_proactive_triggers_refuse_until_scheduler_is_wired() -> None:
    with pytest.raises(BuildSpecError) as refusal:
        _hosted_public_spec({"v": 1, "toggles": {"proactive_triggers": True}})
    text = str(refusal.value)
    assert "unavailable in hosted-public-v1" in text and "platform-owned scheduler" in text
    assert "remove proactive_triggers" in text


@pytest.mark.parametrize("case", ["oversized", "invalid-unicode"])
def test_hosted_public_v1_bounds_resident_system_prompt(case) -> None:
    prompt = "x" * (limits.HOSTED_SYSTEM_PROMPT_MAX_BYTES + 1) if case == "oversized" else "\ud800"
    with pytest.raises(BuildSpecError, match="system_prompt"):
        _hosted_public_spec({"v": 1, "toggles": {}, "system_prompt": prompt})


@pytest.mark.parametrize("spec", [
    [],
    {"v": True, "toggles": {}},
    {"v": 1.0, "toggles": {}},
    {"v": 1, "toggles": []},
    {"v": 1, "toggles": {}, "system_prompt": 0},
    {"v": 1, "toggles": {}, "plan_path": []},
    {"v": 1, "toggles": {}, "plan_path": 0},
    {"v": 1, "toggles": {}, "plan_path": False},
    {"v": 1, "toggles": {}, "plan_path": None},
])
def test_hosted_public_schema_rejects_malformed_and_falsy_internal_values(spec) -> None:
    with pytest.raises(BuildSpecError):
        _hosted_public_spec(spec)


def test_a_store_path_outside_the_workspace_is_refused_and_the_file_is_untouched(tmp_path) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    ws_id = store.create("acct-owner")
    victim = tmp_path / "outside-workspaces" / "victim.jsonl"
    victim.parent.mkdir(parents=True)
    victim.write_text("victim-canary", encoding="utf-8")
    with pytest.raises(BuildSpecError):
        _workspace_bound_spec(store, ws_id, {"v": 1, "toggles": {}, "store_path": str(victim)}, hosted=True)
    assert victim.read_text(encoding="utf-8") == "victim-canary"


def test_hosted_workspace_injects_canonical_persistence_from_public_spec(tmp_path) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    ws_id = store.create("acct-owner")
    bounded = _workspace_bound_spec(store, ws_id, {"v": 1, "toggles": {"planning_tools": True}, "system_prompt": "Keep a plan."},
                                    hosted=True, public=True)
    expected = Path(store.brain_transcript_path(ws_id)).with_name("client.jsonl").absolute()
    assert Path(bounded["store_path"]) == expected
    assert "workspace" not in bounded.get("sandbox", {})


def test_hosted_canonical_transcript_allows_trusted_store_root_symlink(tmp_path) -> None:
    real_root = tmp_path / "real-workspaces"
    real_root.mkdir()
    linked_root = tmp_path / "linked-workspaces"
    try:
        linked_root.symlink_to(real_root, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlinks are unavailable on this platform")
    store = WorkspaceStore(linked_root)
    ws_id = store.create("acct-linked")
    bounded = _workspace_bound_spec(store, ws_id, {"v": 1, "toggles": {}}, hosted=True, public=True)
    assert Path(bounded["store_path"]) == real_root.resolve() / "acct-linked" / ws_id / "transcripts" / "client.jsonl"


def test_hosted_canonical_transcript_refuses_final_file_symlink(tmp_path) -> None:
    store = WorkspaceStore(tmp_path / "workspaces")
    ws_id = store.create("acct-owner")
    client = Path(store.brain_transcript_path(ws_id)).with_name("client.jsonl")
    client.parent.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside.jsonl"
    outside.write_text("outside-canary", encoding="utf-8")
    try:
        client.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("file symlinks are unavailable on this platform")
    with pytest.raises(BuildSpecError, match="must not be a symbolic link"):
        _workspace_bound_spec(store, ws_id, {"v": 1, "toggles": {}}, hosted=True, public=True)
    assert outside.read_text(encoding="utf-8") == "outside-canary"


@pytest.mark.postgres
@pytest.mark.parametrize("field", _INTERNAL_FIELDS)
def test_hosted_workspace_confirmation_refuses_internal_runtime_fields(tmp_path, field, kernel_builds) -> None:
    import hashlib
    store = WorkspaceStore(tmp_path / "workspaces")
    ws_id = store.create("acct-owner")
    content = json.dumps(_internal_field_spec(field, tmp_path))
    store.write_file(ws_id, "design/proposed-spec.json", content, "brain")
    subject_ref = "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()
    # The compiler's field-specific disclosure, independent of the kernel's sanitized refusal.
    with pytest.raises(BuildSpecError, match=field):
        _compile_workspace_proposal(store, ws_id, content, hosted=True)
    host = _BindOnlyHost()
    builds = kernel_builds(store, host)
    deploy = builds.client.deploy.model_dump(mode="json")
    tenant = store.status(ws_id)["user_id"]
    for identity in deploy["identity"]["tokens"]:
        identity["account"] = tenant
    client = replace(builds.client, deploy=DeploySpec.model_validate(deploy))
    destination = BrainBuildDestination(store, host, tenant_id=tenant, workspace_id=ws_id)
    model = CensusTransport("anthropic", [ToolCall("brain.build_agent", {
        "workspace_id": ws_id, "spec_hash": subject_ref}), Text("must not build")])

    async def refused():
        async with serving_designer(builds.settings, client, model, destination=destination,
                                    secrets=EnvSecretResolver(ACT_SECRETS), products=builds.products) as rig:
            run_id = await rig.start(f"brain:{ws_id}", token=REQUESTER_TOKEN, request_key="internal-" + field)
            await rig.execute(run_id)
            # A denied tool is a safe model result; the conversation can finish.
            assert (await rig.result(run_id, token=REQUESTER_TOKEN))["status"] == "completed"
            assert await rig.approvals(run_id, token=REVIEWER_TOKEN) == []
            assert await rig.rows("SELECT * FROM operations WHERE run_id=:r", r=run_id) == []
    run_async(refused())
    assert len(model.requests) == 2
    assert "This call could not be authorized." in model.requests[1].body.decode("utf-8")
    assert store.status(ws_id)["spec_current"] is None
    assert not any(event["type"] == "user_confirmed" for event in store._events(ws_id))
    assert not host.resident
