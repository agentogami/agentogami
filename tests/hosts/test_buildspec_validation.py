"""T05.18: the actual compiler/check report on an owner-bound saved proposal."""

import hashlib
import json
from decimal import Decimal

import pytest
from test_api import ALICE, BOB, CAROL, OPS, api_client, api_db, no_network, on_the_host, serving
from wiring_harness import settings_for

from agentogami.buildspec_schema import load_archetype
from agentogami.buildspec_compile import CompileMeta, to_agentspec
from agentogami.contracts import AgentSpec
from agentogami.kernel.compose import spec_hash


pytestmark = pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio's product layer on a client that is not the brain


@pytest.mark.postgres
def test_t0518_saved_proposal_check_is_real_and_never_registers_or_builds(api_db, tmp_path):
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            created = await api.client.post("/api/workspaces", json={}, headers=ALICE)
            wid = created.json()["workspace_id"]
            draft = load_archetype("browser")
            content = json.dumps(draft)
            saved = await api.client.put(f"/api/workspaces/{wid}/files/design/proposed-spec.json",
                                        json={"content": content}, headers=ALICE)
            assert saved.status_code == 200, saved.text
            before = (await api.client.get(f"/api/workspaces/{wid}/status", headers=ALICE)).json()
            response = await api.client.get(f"/api/workspaces/{wid}/composition", headers=ALICE)
            assert response.status_code == 200, response.text
            result = response.json()
            main = api.kernel.client.spec.models["main"]
            for name, provider in api.kernel.client.deploy.providers.items():   # The report the Studio prints names no provider
                assert name not in response.text and provider.api_key.secret not in response.text
            version = hashlib.sha256(content.encode()).hexdigest()
            # RF-02: a new build declares the summarizer role on the agent's own model, so the check compiles it with it.
            from agentogami.hosts.built_agent_base import default_compile_meta
            meta = default_compile_meta(api.kernel.client.spec, name=wid, version=version)
            assert (meta.model, meta.max_output_tokens) == (main.model, main.max_output_tokens)
            expected, _ = to_agentspec(draft, meta)
            assert expected.models["summarizer"].model == main.model
            raw = expected.model_dump(mode="json")
            # The example's concrete trusted ceiling (10/10/120/.50), plus
            # assist's declared one-hour deadline. No report/helper-derived
            # expectation: the browser preset's 50/900/5 cannot exceed it.
            raw["limits"]["per_run"] = {"model_requests": 10, "tool_calls": 10,
                                         "active_time_s": 120, "deadline": "3600s"}
            raw["budget"]["per_run"] = "0.50"
            raw["policy"] = api.kernel.client.spec.policy.model_dump(mode="json")
            expected = AgentSpec.model_validate(raw)
            assert result["source_hash"] == "sha256:" + hashlib.sha256(content.encode()).hexdigest()
            assert result["spec_hash"] == spec_hash(expected)
            assert result["spec_ref"] is None and result["registered"] is False
            assert result["report"]["ok"] is True
            assert result["report"]["composition"]["profile"] == "assist"
            assert Decimal(result["report"]["composition"]["spend"]["per_run"]) == Decimal("0.50")
            assert result["build_profile"]["profile"] == "assist" and result["build_profile"]["revision"] == 0
            assert result["models"]["main"]["model"] == main.model.partition(":")[2]   # the id, without the provider
            assert result["mapping"]["entries"]
            after = (await api.client.get(f"/api/workspaces/{wid}/status", headers=ALICE)).json()
            assert after == before
            # Registration persists the immutable spec snapshot. A successful
            # dry-run hash must remain unavailable to Composer's real lookup.
            from agentogami.contracts import SpecRejected, SpecRef
            with pytest.raises(SpecRejected, match="no spec snapshot"):
                await api.kernel.composer._snapshot(SpecRef(client_id=api.kernel.spec_ref.client_id,
                                                           name=wid, version=version,
                                                           spec_hash=result["spec_hash"]))

    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0518_composition_owner_guard_precedes_proposal_reads(api_db, tmp_path):
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            wid = (await api.client.post("/api/workspaces", json={}, headers=ALICE)).json()["workspace_id"]
            path = f"/api/workspaces/{wid}/composition"
            # The proposal does not exist. Authentication/ownership must answer
            # before its read could reveal even that fact (I11/).
            assert (await api.client.get(path)).status_code == 401
            for headers in (BOB, CAROL, OPS):
                denied = await api.client.get(path, headers=headers)
                unknown = await api.client.get("/api/workspaces/ws_000000000000/composition", headers=headers)
                assert denied.status_code == unknown.status_code == 404
                assert denied.json() == unknown.json() == {"detail": "unknown workspace"}
            assert (await api.client.post(path, json={"profile": "act"}, headers=ALICE)).status_code == 405

    on_the_host(root, scenario())
