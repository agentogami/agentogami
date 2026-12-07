"""Only the platform's own brain host applies the operator's saved per-run and background-task limits.

The admin routes are mounted on every API host and the `budget_caps` row is the client's, so a saved limit must not reach a kernel that
runs a spec as written: a test-world (evaluation) kernel, a customer agent's host (no product layer), or anything but the brain host.
Each excluded kernel reads its FILE value whatever the row holds, and the admin routes show these limits there as "not used" (a save
of one is 422). The brain host (the product layer) reads the saved row. The mechanism itself is `test_admin_run_limits.py`.
"""
from __future__ import annotations

import dataclasses
from typing import Any

import httpx
import pytest
from sqlalchemy import text
from test_admin_budget_caps import OPS, PATH, capped_client, own_settings
from clients.brain.test_asgi_brain import brain_api_db, brain_client  # noqa: F401
from test_api import api_db, no_network, on_the_host, serving  # noqa: F401
from test_quality_test_world import _world_client, _world_parts, owned_world_resources  # noqa: F401
from wiring_harness import key_secrets, settings_for

from agentogami.contracts import Principal, PrincipalKind, Scope
from agentogami.hosts.admin_routes import limit_files
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.wiring import open_kernel, owns_run_limits
from agentogami.testing.census.models import CensusTransport, Text
from agentogami.testing.conformance.composition import PlaceholderSecrets
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres


async def plant(engine: Any, client_id: str, *, per_run: int | None, task_runs_max: int | None) -> None:
    """A saved row as an operator would have left it (the writer's own tests cover how it gets there)."""
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM budget_caps"))
        await conn.execute(text(
            "INSERT INTO budget_caps (client_id, tenant_id, currency, per_run, task_runs_max, revision, updated_by, updated_at) "
            "VALUES (:c, '*', 'USD', :p, :t, 1, 'u9', now())"), {"c": client_id, "p": per_run, "t": task_runs_max})


async def spend_of_a_start(kernel: Any) -> int:
    """The spend limit a run started now gets: the root scope the start reads (`RootScopeBinding`), in the start's own unit."""
    client_id = kernel.host.settings.client_id
    principal = Principal(client_id=client_id, tenant_id="t1", subject_id="u1", kind=PrincipalKind.USER, scopes=frozenset())
    async with kernel.host.units(Scope(client_id=client_id, tenant_id="t1")) as uow:
        scope, _ = await kernel.root_scope(uow, principal, kernel.clock())
    return scope.limits.spend


def test_the_gate_is_the_brain_host_only() -> None:
    brain, world = object(), object()
    assert owns_run_limits(brain, None) is True
    assert owns_run_limits(None, None) is False, "a host with no product layer (a customer agent's, an exported agent's)"
    assert owns_run_limits(brain, world) is False, "a test-world kernel"
    assert owns_run_limits(brain, None, evaluation_case=world) is False, "an evaluation's own kernel"


def test_a_host_with_no_product_layer_loads_no_brain_skills_even_when_the_run_limit_gate_is_forced_on(
        api_db, tmp_path_factory, monkeypatch) -> None:
    """SK-A4 reads the owner's switched-on skills from the product layer's root (`products.root`), so the load needs the product layer
    itself, not only the gate: a host without one (a customer agent's, an exported agent's) opens, with no brain skills. The real gate
    already says no there (`test_the_gate_is_the_brain_host_only`); this holds the load's own precondition against a forced gate."""
    import agentogami.hosts.wiring as wiring
    monkeypatch.setattr(wiring, "owns_run_limits", lambda *args, **kw: True)
    tmp = tmp_path_factory.mktemp("gate-forced")
    root = capped_client(tmp)

    async def scenario() -> None:
        async with serving(own_settings(api_db, tmp, root), root) as api:
            assert api.kernel._products is None
            assert api.kernel._brain_skills is None

    on_the_host(root, scenario())


def test_a_host_that_is_not_the_brain_reads_its_files_and_refuses_to_save_a_limit_it_does_not_apply(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("gate")
    root = capped_client(tmp)

    async def scenario() -> None:
        async with serving(own_settings(api_db, tmp, root), root) as api:
            await plant(api.host.engine, "t1", per_run=1, task_runs_max=1)
            assert await spend_of_a_start(api.kernel) == 5_000_000, "the file's USD 5 (capped_client), not the row's 1"
            shown = (await api.client.get(PATH, headers=OPS)).json()
            assert (shown["per_run"], shown["per_run_file"], shown["per_run_saved"]) == (None, None, False)
            assert (shown["task_runs_max"], shown["task_runs_max_file"], shown["task_runs_max_saved"]) == (None, None, False)
            base = {name: shown[name] for name in ("platform_day", "trial_day", "paid_day", "paid_accounts", "revision")}
            for change, field in (({"per_run": 2_000_000, "task_runs_max": None}, "per_run"),
                                  ({"per_run": None, "task_runs_max": 2}, "task_runs_max")):
                refused = await api.client.put(PATH, headers=OPS, json={**base, **change})
                assert refused.status_code == 422 and refused.json()["detail"].startswith(field), refused.text
            async with api.host.engine.connect() as conn:
                assert (await conn.execute(text("SELECT per_run, task_runs_max, revision FROM budget_caps"))).one() == (1, 1, 1)

    on_the_host(root, scenario())


def test_a_test_world_kernel_runs_its_target_as_written_whatever_the_row_holds(api_db, tmp_path, owned_world_resources) -> None:
    root = _world_client(tmp_path)
    settings, client = settings_for(api_db, tmp_path, root), load_client(root, "dev")
    file_spend = client.spec.budget.per_run_micro
    assert file_spend is not None

    async def scenario() -> None:
        model = CensusTransport("anthropic", [Text("Done")])
        async with httpx.AsyncClient(transport=model) as http, bootstrap(
                settings, secrets=PlaceholderSecrets()) as host:
            world, _ = _world_parts(host, client)
            async with open_kernel(host, client, http_client=http, _test_world=world) as kernel:
                await plant(kernel.host.engine, settings.client_id, per_run=file_spend + 1_000_000, task_runs_max=None)
                assert await spend_of_a_start(kernel) == file_spend
                assert kernel.root_scope.spend_source is None   # not wired at all

    on_the_host(root, scenario())


def test_the_brain_host_reads_the_saved_limits_at_each_start_and_each_claim(brain_api_db, brain_client, tmp_path) -> None:
    from test_brain_mounting_union import _configure, _serve

    settings, client, products = _configure(brain_api_db, tmp_path, brain_client)
    file_spend = client.spec.budget.per_run_micro
    file_tasks = client.spec.capabilities["tasks"]["max_task_runs_per_deployment"]

    async def scenario() -> None:
        async with _serve(settings, client, products, CensusTransport("anthropic", [])) as (api, kernel):
            controls = kernel.runtime.default._task_starts.controls
            assert limit_files(kernel).per_run == file_spend and limit_files(kernel).task_runs == file_tasks
            async with kernel.host.units(Scope(client_id=settings.client_id, tenant_id="t1")) as uow:
                assert await controls.runs_limit(uow) == file_tasks, "no row: the file's"
            assert await spend_of_a_start(kernel) == file_spend
            await plant(kernel.host.engine, settings.client_id, per_run=10_000_000, task_runs_max=2)   # USD 10: above the USD 8 floor
            assert await spend_of_a_start(kernel) == 10_000_000, "the next start reads the row: no restart"
            async with kernel.host.units(Scope(client_id=settings.client_id, tenant_id="t1")) as uow:
                assert await controls.runs_limit(uow) == 2, "the next claim reads the row: no restart"
            await plant(kernel.host.engine, settings.client_id, per_run=None, task_runs_max=None)
            assert await spend_of_a_start(kernel) == file_spend

    run_async(scenario())


def test_a_saved_per_run_under_the_home_turn_floor_is_not_in_force_and_home_turns_still_start(brain_api_db, brain_client, tmp_path) -> None:
    """The limits count at the provider's list price, so a USD 2 per-run saved before it would stop every Home turn (a Home turn
    is USD 8; `RunScope.narrow` refuses to widen). Under the floor the row is ignored: the start reads the FILE's limit, and the Home turn
    narrows from it. At the floor the row is in force."""
    from agentogami.hosts.home_conversation import HOME_TURN_SPEND_MICRO, home_turn_limits
    from test_brain_mounting_union import _configure, _serve

    settings, client, products = _configure(brain_api_db, tmp_path, brain_client)
    file_spend = client.spec.budget.per_run_micro

    async def scenario() -> None:
        async with _serve(settings, client, products, CensusTransport("anthropic", [])) as (api, kernel):
            assert HOME_TURN_SPEND_MICRO == 8_000_000 and file_spend >= HOME_TURN_SPEND_MICRO
            for under in (1, 2_000_000, 5_000_000, HOME_TURN_SPEND_MICRO - 1):
                await plant(kernel.host.engine, settings.client_id, per_run=under, task_runs_max=None)
                assert await spend_of_a_start(kernel) == file_spend, f"a saved {under} is under the floor: the file's limit reads"
                principal = Principal(client_id=settings.client_id, tenant_id="t1", subject_id="u1", kind=PrincipalKind.USER,
                                      scopes=frozenset())
                async with kernel.host.units(Scope(client_id=settings.client_id, tenant_id="t1")) as uow:
                    scope, _ = await kernel.root_scope(uow, principal, kernel.clock())
                assert scope.narrow(limits=home_turn_limits(kernel.limits)).limits.spend == HOME_TURN_SPEND_MICRO
            await plant(kernel.host.engine, settings.client_id, per_run=HOME_TURN_SPEND_MICRO, task_runs_max=None)
            assert await spend_of_a_start(kernel) == HOME_TURN_SPEND_MICRO, "at the floor the saved limit is in force"

    run_async(scenario())
