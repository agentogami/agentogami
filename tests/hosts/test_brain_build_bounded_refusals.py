"""Live review L1: routes.bounded() refusals (the deployment's run ceiling) were opaque "could not be authorized", and the
Composition check never ran the same check, so it could say ok for a build that is refused.

Unit level: the real _typed_manifest with a stub routes object whose bounded() raises the real SpecRejected shape
(a dict of plain strings), and the real Composition report with the real kernel and the same bounded check patched to refuse."""
import json
from types import SimpleNamespace

import pytest
from test_api import ALICE, api_client, api_db, no_network, on_the_host, serving  # noqa: F401
from wiring_harness import settings_for

from agentogami.buildspec_schema import load_archetype
from agentogami.contracts import SpecRejected
from agentogami.hosts import buildspec_destination as destination_module
from agentogami.hosts.buildspec_destination import _KernelBuildDestination, _SpecRefused

pytestmark = pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio's product layer on a client that is not the brain


CEILING = "candidate exceeds trusted deployment run ceiling"


class _Routes:
    def __init__(self, error):
        self.error = error
        never = lambda spec: pytest.fail("validate ran after bounded refused")
        self.composer = SimpleNamespace(validate=never, validate_build=never)   # The card runs validate_build

    def bounded(self, spec, **kw):
        raise self.error


def _destination(error):
    built = object.__new__(_KernelBuildDestination)
    built.routes, built.client, built.store, built.workspace_id = _Routes(error), SimpleNamespace(spec=None), None, "ws"
    return built


@pytest.mark.parametrize("message", [CEILING, "candidate task controls differ from deployment"])
def test_a_bounded_refusal_is_a_named_refusal_with_the_reason_and_the_next_step(monkeypatch, message):
    monkeypatch.setattr(destination_module, "compile_typed_draft", lambda *a, **kw: (SimpleNamespace(), "sha256:" + "a" * 64, {}, {}))
    monkeypatch.setattr(_KernelBuildDestination, "_compaction", lambda self, source: True)   # RF-02: no workspace store here
    monkeypatch.setattr(_KernelBuildDestination, "_fallbacks", lambda self, source: None)   # The same committed-build read
    with pytest.raises(_SpecRefused) as caught:
        _destination(SpecRejected({"refusals": [message]}))._typed_manifest(SimpleNamespace(spec_hash="a" * 64))
    reason = caught.value.model_reason     # dispatch shows the model any error that carries a str model_reason
    assert message in reason and "deployment-limit" in reason, reason
    assert "lower" in reason and "call brain.build_agent again" in reason, reason


@pytest.mark.postgres
def test_the_composition_check_runs_the_same_bounded_check_for_a_typed_draft_and_a_saved_proposal(api_db, tmp_path, monkeypatch):
    from agentogami.buildspec_compile import CompileMeta, to_agentspec
    from agentogami.hosts import buildspec_validation as validation
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            wid = (await api.client.post("/api/workspaces", json={}, headers=ALICE)).json()["workspace_id"]
            content = json.dumps(load_archetype("browser"))
            assert (await api.client.put(f"/api/workspaces/{wid}/files/design/proposed-spec.json",
                json={"content": content}, headers=ALICE)).status_code == 200

            def rules(report):
                return {r["rule"] for r in report["report"]["refusals"]}
            green = (await api.client.get(f"/api/workspaces/{wid}/composition", headers=ALICE)).json()
            assert "deployment-limit" not in rules(green)
            monkeypatch.setattr(api.kernel._spec_routes, "bounded",
                                lambda spec, **kw: (_ for _ in ()).throw(SpecRejected({"refusals": [CEILING]})))
            red = (await api.client.get(f"/api/workspaces/{wid}/composition", headers=ALICE)).json()
            assert "deployment-limit" in rules(red) and red["report"]["ok"] is False, red["report"]
            assert any(CEILING in r["message"] for r in red["report"]["refusals"])
            # the typed draft path
            main = api.kernel.client.spec.models["main"]
            spec, _ = to_agentspec(load_archetype("browser"), CompileMeta(name=wid, version="v1", model=main.model,
                                                                         max_output_tokens=main.max_output_tokens))
            monkeypatch.setattr(destination_module, "compile_typed_draft", lambda *a, **kw: (spec, "s", {}, {}))
            monkeypatch.setattr(validation, "_compaction", lambda *a: True)   # RF-02: no workspace store here
            typed = validation._typed_report(api.kernel, None, wid, SimpleNamespace(spec_hash="a" * 64))
            assert "deployment-limit" in {r.rule for r in typed.report.refusals} and typed.report.ok is False
    on_the_host(root, scenario())
