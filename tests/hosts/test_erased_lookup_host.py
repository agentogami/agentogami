"""S5: the host's erased lookup runs before the workspace filesystem lookup and the Run/spec decode.

A receipt is planted into `erased_runs` for a run the real API admitted (nothing writes it yet). The workspace
store lookup and every stored-run decoder are then made to raise, and a brain workspace's files are removed:
`SpecRoutes._start_authenticated`, `_start_bound`, `_continue_fresh`, the HTTP start, result,
designed result, events and inspect routes still answer from the receipt, insert no row, and keep the
existing `request_key_reused` for another body. A key with no receipt is unchanged.
"""
import shutil
import sys
from pathlib import Path

import pytest
from sqlalchemy import func, select
from test_api import ALICE, BOB, OPS, api_client, api_db, no_network, on_the_host, serving  # noqa: F401
from wiring_harness import settings_for

_RUNTIME_TESTS = str(Path(__file__).resolve().parents[1] / "kernel" / "runtime")
if _RUNTIME_TESTS not in sys.path:
    sys.path.insert(0, _RUNTIME_TESTS)

from erased_harness import plant_erased_async  # noqa: E402

from agentogami.contracts import Conflict, ConflictKind, Scope  # noqa: E402
from agentogami.hosts.product import ProductServices  # noqa: E402
from agentogami.kernel.state import repositories, tables  # noqa: E402
from agentogami.kernel.state.erased import RunErased  # noqa: E402
from agentogami.testing.census.models import CensusTransport  # noqa: E402

pytestmark = [pytest.mark.postgres, pytest.mark.usefixtures("studio_on_a_non_brain_client")]


async def counts(api):
    async with api.host.engine.connect() as connection:
        return [await connection.scalar(select(func.count()).select_from(table).where(
            table.c.client_id == api.host.settings.client_id)) for table in (
                tables.runs, tables.run_requests, tables.budget_scopes, tables.outbox_events)]


def arm(monkeypatch):
    """Stored-run decoders raise; the workspace store lookup is recorded (returned list) and delegated."""
    def boom(*args, **kwargs):
        raise AssertionError("a lookup reached a stored run decoder after the receipt")
    monkeypatch.setattr(repositories, "run_from_row", boom)
    monkeypatch.setattr(repositories.RunRepository, "get", boom)
    monkeypatch.setattr(repositories.RunRepository, "session_holder", boom)
    owned_calls, real = [], ProductServices.owned

    def spy(self, *args, **kwargs):
        owned_calls.append(args)
        return real(self, *args, **kwargs)
    monkeypatch.setattr(ProductServices, "owned", spy)
    return owned_calls


def test_erased_key_and_readers_answer_from_the_receipt_before_files_and_decoders(api_db, tmp_path, monkeypatch):
    root = api_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root, model=CensusTransport("anthropic", [])) as api:
            client, runtime = api.client, api.kernel.runtime
            wid = (await client.post("/api/workspaces", headers=ALICE, json={})).json()["workspace_id"]
            session, body = f"brain:{wid}", {"input": "erase me", "request_key": "erased-brain-key"}
            first = await client.post(f"/api/sessions/{session}/runs", headers=ALICE, json=body)
            assert first.status_code == 202, first.text
            run_id = first.json()["run_id"]
            plain = await client.post("/api/sessions/plain-erased/runs", headers=ALICE,
                json={"input": "plain", "request_key": "erased-plain-key"})
            plain_id = plain.json()["run_id"]
            live = await client.post("/api/sessions/plain-live/runs", headers=ALICE,
                json={"input": "live", "request_key": "live-key"})
            async with api.host.units(Scope.system(api.host.settings.client_id)) as uow:
                owner = (await uow.runs.get(run_id)).principal
            await plant_erased_async(api.host.engine, run_id)
            await plant_erased_async(api.host.engine, plain_id)
            for path in (root / "workspaces").rglob(wid):
                shutil.rmtree(path)
            owned_calls = arm(monkeypatch)
            before = await counts(api)

            # Typed outcome at the host seams, then the HTTP surface (404: RunErased is a NotFound).
            with pytest.raises(RunErased) as typed:
                await runtime._start_authenticated(owner, session, body["input"], body["request_key"])
            assert typed.value.receipt.run_id == run_id
            with pytest.raises(RunErased):
                await runtime._start_authenticated(owner, "plain-erased", "plain", "erased-plain-key")
            with pytest.raises(Conflict) as reused:
                await runtime._start_authenticated(owner, session, "another body", body["request_key"])
            assert reused.value.kind is ConflictKind.REQUEST_KEY_REUSED
            with pytest.raises(RunErased):  # `_start_bound` alone, past the top-level lookup
                await runtime._start_bound(owner, "plain-erased", "plain", "erased-plain-key")
            with pytest.raises(RunErased):
                await runtime._continue_fresh(run_id, owner, "go on", "fresh-key")
            with pytest.raises(RunErased):
                await runtime.result(run_id, owner)
            with pytest.raises(RunErased):  # RF-18b `_refuse_trial_id` guards inspect and cancel too: the receipt before any decode
                await runtime.inspect(run_id, owner)
            with pytest.raises(RunErased):
                await runtime.cancel(run_id, owner)

            assert (await client.post(f"/api/sessions/{session}/runs", headers=ALICE, json=body)).status_code == 404
            assert (await client.post("/api/sessions/plain-erased/runs", headers=ALICE,
                json={"input": "plain", "request_key": "erased-plain-key"})).status_code == 404
            changed = await client.post("/api/sessions/plain-erased/runs", headers=ALICE,
                json={"input": "plain changed", "request_key": "erased-plain-key"})
            assert changed.status_code == 409 and changed.json() == {"kind": "request_key_reused"}
            for path in (f"/api/runs/{run_id}", f"/api/runs/{run_id}/events"):
                assert (await client.get(path, headers=ALICE)).status_code == 404, path
            assert (await client.get(f"/api/runs/{run_id}/inspect", headers=OPS)).status_code == 404
            assert (await client.post(f"/api/runs/{run_id}/continue-fresh", headers=ALICE,
                json={"input": "go on", "request_key": "fresh-key"})).status_code == 404
            assert await counts(api) == before, "an erased key admitted nothing and inserted no request row"
            assert owned_calls == [], "no erased start, replay or read reached the workspace store lookup"
            # The designed result checks the owner first (its files are gone here), then the receipt.
            gone = await client.get(f"/api/workspaces/{wid}/agent/runs/{run_id}", headers=ALICE)
            assert gone.status_code == 404 and len(owned_calls) == 1
            # Another subject never sees the receipt: its own key admits normally once the decoders return.
            monkeypatch.undo()
            other = await client.post("/api/sessions/plain-bob/runs", headers=BOB,
                json={"input": "plain", "request_key": "erased-plain-key"})
            assert other.status_code == 202, other.text
            # No existence oracle (decoders restored): another subject naming ALICE's erased run id gets exactly what
            # a run id that never existed gets, for a workspace it does not own and for its own.
            bob_wid = (await client.post("/api/workspaces", headers=BOB, json={})).json()["workspace_id"]
            never = "run_" + "0" * 32
            for workspace in (wid, bob_wid):
                seen = [await client.get(f"/api/workspaces/{workspace}/agent/runs/{each}", headers=BOB)
                        for each in (run_id, plain_id, never)]
                assert {(r.status_code, r.text) for r in seen} == {(seen[2].status_code, seen[2].text)}, workspace
            # A run with no receipt replays as before.
            again = await client.post("/api/sessions/plain-live/runs", headers=ALICE,
                json={"input": "live", "request_key": "live-key"})
            assert again.status_code == 202 and again.json() == live.json()
    on_the_host(root, scenario())
