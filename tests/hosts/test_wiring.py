"""T02.42 part 1: the production kernel wiring (work item 02.42a; runtime-hosts.md section 4 "Ports injected by
bootstrap"; design section 4.4 L328-331, section 7.1, section 9.1 L921; the stage-2 integration review's C1-C13;
).

`open_kernel(host, client)` builds the kernel a host serves, once, on the ports `bootstrap` built: one HTTP client
and one clock for every component, the root scope and the ceiling from the spec's policy and run limits, the spill
on the host's artifact store, and the outbox relay running for as long as the block is open. Everything it built
is released in reverse order on exit and on a start that fails part-way. `python -m agentogami.hosts` loads the
client's files before any database and maps each refusal to one line.

The client is a copy of `examples/assist_minimal`; the model is the census transport, reached only through the
`http_client` (the one swap), and a real HTTP transport is refused outright (`no_network`).
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from types import ModuleType

import httpx
import psycopg.errors as psycopg_errors
import pytest
from pydantic import BaseModel
from pydantic_ai import Tool
from pydantic_ai.toolsets import FunctionToolset
from sqlalchemy import exc as sa_exc
from sqlalchemy import text
from wiring_harness import (
    DSN_VARIABLE,
    FAKE_KEY,
    KEY_VARIABLE,
    TENANT,
    app_name,
    copy_client,
    database_url,
    edit_yaml,
    eventually,
    key_secrets,
    new_id,
    open_connections,
    principal,
    restored_imports,
    settings_for,
    wait_until,
    with_extra_tools,
)

from agentogami.adapters.secrets import variable_for
from agentogami.contracts import (ApprovalNever, BudgetMode, BudgetSpec, CapabilityParts, EffectClass, Limits, Principal,
                               RunScope, RunStatus, Scope, SecretRef, SpecRejected, ToolBinding, ToolOutcome,
                               ToolSpec, ToolsetBinding)
from agentogami.hosts import __main__ as main_module
from agentogami.hosts import bootstrap as bootstrap_module
from agentogami.hosts import wiring
from agentogami.hosts.__main__ import main
from agentogami.hosts.bootstrap import Host, bootstrap
from agentogami.hosts.client import ClientFileMissing, load_client, put_client_on_path
from agentogami.hosts.settings import HostSettings, SettingsError
from agentogami.hosts.wiring import Kernel, kernel_factory, open_kernel
from agentogami.kernel.budget import check_spend
from agentogami.kernel.compose import ProfileNotBuilt, validate
from agentogami.kernel.dispatch import KernelToolCapability
from agentogami.kernel.dispatch.spill import PERSISTED_OUTPUT_TAG
from agentogami.kernel.state.migrate import upgrade
from agentogami.kernel.policy.scoping import root_scope as scope_for_mode
from agentogami.testing.fakes.capability import FakeDescriptor
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import PgSchema, isolated_schema, run_async

postgres = pytest.mark.postgres  # the tests that need the Postgres test database

FROZEN = datetime(2001, 2, 3, 12, 0, tzinfo=timezone.utc)  # far from today: a second clock cannot hide
NEVER_PRINTED = "postgresql+psycopg://agentogami:never-printed@127.0.0.1:1/agentogami"


class Frozen:
    """A clock stopped at `now`."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class RecordingClient(httpx.AsyncClient):
    """The HTTP client the host makes, noted in `made`; requests go to `transport` (none sends: see `no_network`)."""

    made: list[RecordingClient] = []
    transport: httpx.AsyncBaseTransport | None = None

    def __init__(self, **kwargs: Any) -> None:
        self.given = dict(kwargs)  # what the host asked for, before the test's transport is added
        if RecordingClient.transport is not None:
            kwargs.setdefault("transport", RecordingClient.transport)
        super().__init__(**kwargs)
        RecordingClient.made.append(self)


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """A real HTTP transport refuses to send: only the census answers a model request here."""

    async def refuse(self: Any, request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"a real HTTP request was attempted: {request.method} {request.url.host}")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)


@pytest.fixture
def never_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    """A start these tests refuse must never reach the wait for a stop signal: if it does, it fails at once
    instead of serving until a signal that never comes."""

    async def started(stop: asyncio.Event) -> None:
        raise AssertionError("the host started and is waiting for a stop signal")

    monkeypatch.setattr(main_module, "wait_for_stop", started)


@pytest.fixture
def host_client(monkeypatch: pytest.MonkeyPatch) -> type[RecordingClient]:
    """The host's own HTTP client, recorded: `open_kernel` makes it when it is given none."""
    RecordingClient.made = []
    RecordingClient.transport = None
    monkeypatch.setattr(wiring.httpx, "AsyncClient", RecordingClient)
    return RecordingClient


@pytest.fixture(scope="module")
def wiring_db(pg_schema: PgSchema) -> Iterator[PgSchema]:
    """A schema of its own for this module, migrated to head."""
    with isolated_schema(pg_schema.url) as schema:

        async def migrate() -> None:
            engine = schema.engine()
            try:
                await upgrade(engine, contract=True)
            finally:
                await engine.dispose()

        run_async(migrate())
        yield schema


async def fetch(host: Host, sql: str, **params: Any) -> list[dict[str, Any]]:
    async with host.engine.connect() as connection:
        return [dict(row._mapping) for row in await connection.execute(text(sql), params)]


async def run_one(kernel: Kernel, who: Principal, words: str = "one two three") -> str:
    """One run of `who`, started, claimed and executed to its end; its id."""
    run_id = await kernel.runtime.start(who, new_id("session"), f"how many words are in '{words}'?", new_id("request"))
    [lease] = await kernel.runtime.claim(new_id("worker"), 1)
    assert lease.run_id == run_id
    await kernel.runtime.execute(lease)
    return run_id


def kernel_capability(engine: Any) -> KernelToolCapability:
    [kernel] = [cap for cap in engine.root_capability.capabilities if isinstance(cap, KernelToolCapability)]
    return kernel


def one_line(stderr: str) -> str:
    lines = stderr.strip().splitlines()
    assert len(lines) == 1, stderr
    assert "Traceback" not in stderr
    return lines[0]


# --- open_kernel: a run, end to end ----------------------------------------------------------------------


@postgres
def test_host_scanner_installs_real_operation_recovery(wiring_db, tmp_path, monkeypatch):
    from contextlib import AsyncExitStack
    from agentogami.hosts.scanner import Scanner
    from agentogami.kernel.dispatch.reconciliation import OperationRecovery
    root = copy_client(tmp_path)
    settings = settings_for(wiring_db, tmp_path, root)
    census = CensusTransport("anthropic", [])

    async def go():
        async with httpx.AsyncClient(transport=census) as http, bootstrap(settings, secrets=key_secrets()) as host:
            async with open_kernel(host, load_client(root, "dev"), http_client=http) as kernel:
                service = getattr(kernel, "recovery", None)
                assert isinstance(service, OperationRecovery), "production kernel must expose its real reconciler"
                installed = []
                class ObserveScanner(Scanner):
                    def __init__(self, *args, **kwargs):
                        installed.append(kwargs.get("reconcile"))
                        super().__init__(*args, **kwargs)
                monkeypatch.setattr(main_module, "Scanner", ObserveScanner)
                async with AsyncExitStack() as stack:
                    await main_module._start_loops(stack, settings, kernel.runtime,
                                                  reconcile=service.reconcile_admitted)
                    assert installed == [service.reconcile_admitted]
                assert not census.requests
    with restored_imports():
        put_client_on_path(root)
        run_async(go())


@postgres
def test_open_kernel_capability_tools_and_chat_ownership_share_complete_map(
    wiring_db: PgSchema, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Actual host assembly owns every native/toolset tool, including READ task tools;
    the same completed map supplies ceiling, Work scope and Chat subtraction. No inferred root."""
    root = copy_client(tmp_path)
    ids = ("tasks", "execution", "verification", "lookup")
    from agentogami.capabilities.catalog import CATALOG as SHIPPED_CATALOG
    from agentogami.testing.tasks import fixture_client
    task_tools = {"create_task", "attach_task", "read_task", "list_tasks", "revise_task", "todo_write",
                  "set_task_state", "ws_write", "ws_read", "ws_list", "set_auto_resume", "ws_edit", "ws_glob", "ws_grep"}
    tasks_client = fixture_client()
    edit_yaml(root / "agent.yaml", lambda spec: spec.update(profile="act", capabilities={
        key: dict(tasks_client.spec.capabilities["tasks"]) if key == "tasks" else {} for key in reversed(ids)}))
    edit_yaml(root / "deploy" / "dev.yaml", lambda deploy: deploy.setdefault("budget", {}).update(
        principal_day=tasks_client.deploy.budget.principal_day.model_dump(mode="json")))
    effects, contexts = [], []

    class NoArgs(BaseModel):
        pass

    class Descriptor(FakeDescriptor):
        def build(self, ctx: Any) -> CapabilityParts:
            contexts.append(ctx)
            declared = ToolSpec(name=f"{self.id}.read", version="1", input_model=NoArgs,
                                effect=EffectClass.READ, scopes=frozenset({"text.read"}), approval=ApprovalNever())
            if self.id == "verification":
                async def lookup() -> str:
                    effects.append(self.id)
                    return "verified"
                return CapabilityParts(toolsets=(ToolsetBinding(
                    toolset=FunctionToolset([Tool(lookup, name=declared.name)]), specs=(declared,),
                ),))
            async def lookup(action: Any, ctx: Any) -> ToolOutcome:
                effects.append(self.id)
                return ToolOutcome.success(receipt=None, model_result="looked up")
            return CapabilityParts(tools=(ToolBinding(spec=declared, fn=lookup),))

    module = ModuleType("wiring_capability_probe")
    for key in set(ids) - {"tasks"}:
        setattr(module, key, Descriptor(key))
    monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(wiring, "CATALOG", {key: SHIPPED_CATALOG[key] if key == "tasks"
        else f"{module.__name__}:{key}" for key in ids})
    settings = settings_for(wiring_db, tmp_path, root)
    census = CensusTransport("anthropic", [ToolCall("lookup.read", {}), Text("done")])
    who = principal(settings.client_id)

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=census) as http, bootstrap(settings, secrets=key_secrets()) as host:
            async with open_kernel(host, load_client(root, "dev"), http_client=http) as kernel:
                expected = {"text.word_count", "read_artifact", "search_artifact", *task_tools,
                            *(f"{key}.read" for key in ids if key != "tasks")}
                tools, owners = kernel.composer._assembled_tools(kernel.spec_ref)
                assert {tool.name for tool in tools} == expected
                assert dict(owners) == {**{name: "tasks" for name in task_tools},
                                       **{f"{key}.read": key for key in ids if key != "tasks"}}
                with pytest.raises(TypeError):
                    owners["lookup.read"] = "tasks"
                assembled = await kernel.composer.assemble(kernel.spec_ref)
                assert assembled.ceiling.allowed_tools == expected
                assert {tool.name for tool in kernel.root_scope.tools} == expected
                assert dict(kernel.root_scope.capability_of) == dict(owners)
                chat = scope_for_mode(who, kernel.root_scope.tools, kernel.limits, kernel.clock() + timedelta(seconds=60),
                                      mode="chat", capability_of=kernel.root_scope.capability_of)
                assert chat.allowed_tools == {"text.word_count", "lookup.read", "read_artifact", "search_artifact"}
                run_id = await run_one(kernel, who)
                assert (await kernel.runtime.result(run_id, who)).status is RunStatus.COMPLETED
                assert effects == ["lookup"] and len(census.requests) == 2
                assert len(contexts) == 9  # three probes: host check, explicit reassembly, runtime assembly
                assert all(ctx.resolve_path("nested") == (root / "nested").resolve() and not ctx.binding for ctx in contexts)
                wrong = kernel.spec_ref.model_copy(update={"name": "another-name"})
                with pytest.raises(SpecRejected):
                    kernel.composer._assembled_tools(wrong)
                # A descriptor changing its ToolSpec surface cannot widen the root map at reassembly.
                original = module.lookup.build
                def changed(ctx: Any) -> CapabilityParts:
                    parts = original(ctx)
                    binding = parts.tools[0]
                    return CapabilityParts(tools=(ToolBinding(spec=binding.spec.model_copy(update={"name": "new.read"}),
                                                               fn=binding.fn),))
                monkeypatch.setattr(module.lookup, "build", changed)
                with pytest.raises(SpecRejected):
                    await kernel.composer.assemble(kernel.spec_ref)

    with restored_imports():
        put_client_on_path(root)
        run_async(scenario())


@postgres
@pytest.mark.parametrize("changed", [False, True])
def test_boot_supersedes_changed_tool_approval_before_worker_claim(wiring_db, tmp_path, monkeypatch, changed):
    import importlib

    root = copy_client(tmp_path)
    edit_yaml(root / "agent.yaml", lambda spec: spec.setdefault("policy", {}).update(approvals={
        "text.word_count": {"reviewers": {"role": "supervisor"}},
    }))
    edit_yaml(root / "agent.yaml", lambda spec: spec.update(profile="act"))
    settings = settings_for(wiring_db, tmp_path, root)
    census = CensusTransport("anthropic", [ToolCall("text.word_count", {"text": "one two"}), Text("Tool changed.")])
    who = principal(settings.client_id)

    async def scenario():
        async with httpx.AsyncClient(transport=census) as http, bootstrap(settings, secrets=key_secrets()) as host:
            client = load_client(root, "dev")
            async with open_kernel(host, client, http_client=http) as kernel:
                run_id = await run_one(kernel, who)
                assert (await kernel.runtime.result(run_id, who)).status is RunStatus.WAITING_APPROVAL
            module = importlib.import_module("tools")
            old = module.word_count

            async def forbidden(*args):
                raise AssertionError("boot-superseded tool executed")

            monkeypatch.setattr(module, "word_count", old.model_copy(update={
                "spec": old.spec.model_copy(update={"version": "2" if changed else "1"}), "fn": forbidden,
            }))
            async with open_kernel(host, client, http_client=http) as kernel:
                [approval] = await fetch(host, "SELECT status FROM approvals WHERE run_id=:r", r=run_id)
                if not changed:
                    assert approval["status"] == "pending"
                    assert await kernel.runtime.claim("unchanged-worker", 1) == []
                    return
                assert approval["status"] == "superseded"
                [lease] = await kernel.runtime.claim("boot-worker", 1)
                await kernel.runtime.execute(lease)
                result = await kernel.runtime.result(run_id, who)
                assert result.status is RunStatus.COMPLETED and result.pending_approvals == ()
                [row] = await fetch(host, "SELECT status FROM operations WHERE run_id=:r", r=run_id)
                assert row["status"] == "rejected"
    with restored_imports():
        put_client_on_path(root)
        run_async(scenario())


@postgres
def test_open_kernel_runs_a_client_run_to_completed_on_a_fake_model(wiring_db: PgSchema, tmp_path: Path) -> None:
    """A real client folder, the fake model through `http_client`, and `start` -> `claim` -> `execute`: the run
    calls the client's tool, ends `completed` with the model's answer, and its events reach the outbox and are
    relayed (every row marked exported) while the kernel is open. The client the caller passed is still open
    after the block: it is the caller's to close."""
    root = copy_client(tmp_path)
    settings = settings_for(wiring_db, tmp_path, root)
    census = CensusTransport("anthropic", [ToolCall("text.word_count", {"text": "one two three"}), Text("It has 3 words.")])
    who = principal(settings.client_id)

    async def scenario() -> tuple[Any, list[dict[str, Any]]]:
        async with httpx.AsyncClient(transport=census) as http, bootstrap(settings, secrets=key_secrets()) as host:
            async with open_kernel(host, load_client(root, "dev"), http_client=http) as kernel:
                assert kernel.http_client is http
                run_id = await run_one(kernel, who)
                result = await kernel.runtime.result(run_id, who)

                async def relayed() -> bool:
                    rows = await fetch(host, "SELECT exported_at FROM outbox_events WHERE run_id = :r", r=run_id)
                    return bool(rows) and all(row["exported_at"] is not None for row in rows)

                await eventually(relayed, "the run's events to be relayed")
                events = await fetch(host, "SELECT type FROM outbox_events WHERE run_id = :r ORDER BY seq", r=run_id)
            assert not http.is_closed, "a client the caller passed is the caller's to close"
            return result, events

    with restored_imports():
        put_client_on_path(root)
        result, events = run_async(scenario())
    assert result.status is RunStatus.COMPLETED
    assert result.output == "It has 3 words."
    assert len(census.requests) == 2
    assert "3 words" in census.requests[1].body.decode(), "the tool ran, and its result went back to the model"
    assert events[-1]["type"] == "run.completed"


@postgres
def test_a_kernel_opened_beside_the_hosts_own_runs_on_the_hosts_model_choice(wiring_db: PgSchema, tmp_path: Path) -> None:
    """A draft's try and a quality case open their own kernel without product services; given the host composer's model-choice hook
    (`_model_choices`), the run there assembles with it, so what is tried and graded runs on the model the owner chose."""
    from agentogami.kernel.compose.composer import ModelChoice
    root = copy_client(tmp_path)

    def second_row(deploy: dict[str, Any]) -> None:
        row = dict(deploy["providers"]["anthropic"]["models"]["claude-sonnet-4-6"])
        deploy["providers"]["anthropic"]["models"]["claude-opus-4-6"] = row
    edit_yaml(root / "deploy" / "dev.yaml", second_row)
    settings = settings_for(wiring_db, tmp_path, root)
    census = CensusTransport("anthropic", [ToolCall("text.word_count", {"text": "one"}), Text("It has 1 word.")])
    asked: list[str] = []

    async def chosen(spec_ref: Any) -> ModelChoice:
        asked.append(spec_ref.name)
        return ModelChoice(model="anthropic:claude-opus-4-6", tune=False)

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=census) as http, bootstrap(settings, secrets=key_secrets()) as host:
            async with open_kernel(host, load_client(root, "dev"), http_client=http, _model_choices=chosen) as kernel:
                assert kernel.composer._model_choice_for is chosen
                await run_one(kernel, principal(settings.client_id), "one")

    with restored_imports():
        put_client_on_path(root)
        run_async(scenario())
    assert asked, "the hook was asked at the run's assembly"
    assert {json.loads(request.body)["model"] for request in census.requests} == {"claude-opus-4-6"}


@postgres
def test_open_kernel_uses_one_clock_everywhere(wiring_db: PgSchema, tmp_path: Path) -> None:
    """A frozen clock far from today shows in runtime's deadline and lease, in budget's principal day row and in
    dispatch's kernel capability: one clock, given to all three."""
    root = copy_client(tmp_path)
    edit_yaml(root / "deploy" / "dev.yaml", lambda deploy: deploy.update(
        budget={"principal_day": {"amount": 5_000_000, "currency": "USD"}}
    ))
    settings = settings_for(wiring_db, tmp_path, root)
    clock = Frozen(FROZEN)
    census = CensusTransport("anthropic", [Text("hello")])
    who = principal(settings.client_id)

    async def scenario() -> dict[str, Any]:
        async with httpx.AsyncClient(transport=census) as http, bootstrap(settings, secrets=key_secrets()) as host:
            async with open_kernel(host, load_client(root, "dev"), http_client=http, clock=clock) as kernel:
                run_id = await kernel.runtime.start(who, new_id("session"), "hi", new_id("request"))
                [lease] = await kernel.runtime.claim(new_id("worker"), 1)
                await kernel.runtime.execute(lease)
                agent = await kernel.composer.assemble(kernel.spec_ref)
                [run] = await fetch(host, "SELECT status, deadline FROM runs WHERE run_id = :r", r=run_id)
                days = await fetch(
                    host, "SELECT period FROM budget_scopes WHERE client_id = :c AND kind = 'principal'",
                    c=settings.client_id,
                )
                return {
                    "run": run, "lease": lease, "days": days, "capability": kernel_capability(agent.engine),
                    "kernel": kernel,
                }

    with restored_imports():
        put_client_on_path(root)
        seen = run_async(scenario())
    assert seen["run"]["status"] == "completed"
    assert seen["run"]["deadline"] == FROZEN + timedelta(seconds=3600), "runtime: the assist profile's deadline"
    assert seen["lease"].lease_expires_at == FROZEN + timedelta(seconds=settings.lease_s), "runtime: the lease"
    assert [day["period"] for day in seen["days"]] == ["2001-02-03"], "budget: the principal's day"
    assert seen["capability"].clock is clock, "dispatch: the kernel capability"
    assert seen["kernel"].clock is clock


@postgres
def test_open_kernel_puts_the_accounts_of_the_plans_file_on_the_paid_day_cap(wiring_db: PgSchema, tmp_path: Path) -> None:
    """`deploy/<env>.plans.yaml` puts its accounts on the paid cap, every other account stays on the deploy file's
    `budget.principal_day` (the trial cap): the principals' day rows of one day show the two caps."""
    import yaml
    root = copy_client(tmp_path)
    edit_yaml(root / "deploy" / "dev.yaml", lambda deploy: deploy.update(
        budget={"principal_day": {"amount": 2_000_000, "currency": "USD"}}))
    (root / "deploy" / "dev.plans.yaml").write_text(yaml.safe_dump(
        {"paid": {"day": {"amount": 50_000_000, "currency": "USD"}, "accounts": [TENANT]}}), encoding="utf-8")
    settings = settings_for(wiring_db, tmp_path, root)
    census = CensusTransport("anthropic", [Text("hello"), Text("hello")])
    paid_client = principal(settings.client_id)
    trial_client = paid_client.model_copy(update={"tenant_id": "other-account"})

    async def scenario() -> list[dict[str, Any]]:
        async with httpx.AsyncClient(transport=census) as http, bootstrap(settings, secrets=key_secrets()) as host:
            async with open_kernel(host, load_client(root, "dev"), http_client=http) as kernel:
                for who in (paid_client, trial_client):
                    await run_one(kernel, who)
                return await fetch(host, "SELECT tenant_id, allowance FROM budget_scopes WHERE client_id = :c AND "
                                         "kind = 'principal' ORDER BY tenant_id", c=settings.client_id)

    with restored_imports():
        put_client_on_path(root)
        rows = run_async(scenario())
    assert [(row["tenant_id"], row["allowance"]) for row in rows] == [("other-account", 2_000_000), (TENANT, 50_000_000)]


@postgres
def test_kernel_factory_hands_its_http_client_and_clock_to_open_kernel(wiring_db: PgSchema, tmp_path: Path) -> None:
    """`kernel_factory(client, http_client=..., clock=...)(host)` is `open_kernel(host, client, ...)` with the same
    swaps: the kernel it yields holds that client and that clock, on that host, and the client is left open."""
    root = copy_client(tmp_path)
    settings = settings_for(wiring_db, tmp_path, root)
    clock = Frozen(FROZEN)

    async def scenario() -> dict[str, Any]:
        async with httpx.AsyncClient(transport=CensusTransport("anthropic", [])) as http:
            async with bootstrap(settings, secrets=key_secrets()) as host:
                factory = kernel_factory(load_client(root, "dev"), http_client=http, clock=clock)
                async with factory(host) as kernel:
                    seen = {
                        "kernel": isinstance(kernel, Kernel), "host": kernel.host is host,
                        "http_client": kernel.http_client is http, "clock": kernel.clock is clock,
                    }
                seen["http_open"] = not http.is_closed
                return seen

    with restored_imports():
        put_client_on_path(root)
        seen = run_async(scenario())
    assert seen == {"kernel": True, "host": True, "http_client": True, "clock": True, "http_open": True}


@postgres
def test_open_kernel_root_scope_comes_from_policy_and_run_limits(wiring_db: PgSchema, tmp_path: Path) -> None:
    """The run's tools are the spec's tools whose scopes the principal holds, its limits the spec's run limits
    (`policy.max_policy_denials` included, spend the budget's `per_run`), and its deadline the spec's; the policy
    revision is the one `register` recorded; and the ceiling is the same parts with every tool."""
    root = copy_client(tmp_path)
    with_extra_tools(root)

    def change(spec: dict[str, Any]) -> None:
        spec["policy"] = {"max_policy_denials": 5}
        spec["limits"]["per_run"].update(model_requests=7, tool_calls=9, deadline="2h")

    edit_yaml(root / "agent.yaml", change)
    settings = settings_for(wiring_db, tmp_path, root)
    reader = principal(settings.client_id, "text.read")
    both = principal(settings.client_id, "text.read", "notes.read", subject_id="u2")
    limits = Limits(model_requests=7, tool_calls=9, active_time_s=120.0, policy_denials=5, spend=500_000)
    deadline = FROZEN + timedelta(hours=2)

    async def scenario() -> dict[str, Any]:
        async with httpx.AsyncClient(transport=CensusTransport("anthropic", [])) as http:
            async with bootstrap(settings, secrets=key_secrets()) as host:
                async with open_kernel(host, load_client(root, "dev"), http_client=http, clock=Frozen(FROZEN)) as kernel:
                    runs = {}
                    for who in (reader, both):
                        run_id = await kernel.runtime.start(who, new_id("session"), "hi", new_id("request"))
                        async with host.units(Scope(client_id=settings.client_id, tenant_id=TENANT)) as uow:
                            runs[who.subject_id] = await uow.runs.get(run_id)
                    agent = await kernel.composer.assemble(kernel.spec_ref)
                    revisions = await fetch(
                        host, "SELECT revision FROM policy_revisions WHERE client_id = :c", c=settings.client_id
                    )
                    return {"runs": runs, "ceiling": agent.ceiling, "revisions": revisions, "kernel": kernel}

    with restored_imports():
        put_client_on_path(root)
        seen = run_async(scenario())
    runs = seen["runs"]
    # Both artifact readers are kernel READ tools with no scope; the source check applies inside each tool.
    assert runs["u1"].scope == RunScope(
        allowed_tools=frozenset({"text.word_count", "text.big", "read_artifact", "search_artifact"}), limits=limits, depth=0,
        deadline=deadline,
    )
    assert runs["u2"].scope == RunScope(
        allowed_tools=frozenset({"text.word_count", "text.big", "notes.read", "read_artifact", "search_artifact"}), limits=limits,
        depth=0, deadline=deadline,
    )
    [revision] = seen["revisions"]
    assert runs["u1"].policy_revision == runs["u2"].policy_revision == revision["revision"]
    assert seen["ceiling"] == RunScope(
        allowed_tools=frozenset({"text.word_count", "text.big", "notes.read", "read_artifact", "search_artifact"}), limits=limits,
        depth=0, deadline=deadline,
    )
    assert seen["kernel"].limits == limits


@postgres
def test_open_kernel_spills_a_large_result(wiring_db: PgSchema, tmp_path: Path) -> None:
    """The kernel's spill is set, on the host's artifact store: a read result over its tool's limit is stored as
    an artifact of the run, and the model gets its `<persisted-output>` block."""
    root = copy_client(tmp_path)
    with_extra_tools(root)
    settings = settings_for(wiring_db, tmp_path, root)
    census = CensusTransport("anthropic", [ToolCall("text.big", {}), Text("done")])
    who = principal(settings.client_id)

    async def scenario() -> dict[str, Any]:
        async with httpx.AsyncClient(transport=census) as http, bootstrap(settings, secrets=key_secrets()) as host:
            async with open_kernel(host, load_client(root, "dev"), http_client=http) as kernel:
                assert kernel.spill is not None
                assert kernel.spill.store is host.artifacts
                # S3: the native kernel's spill writes through the host's owned write port.
                from agentogami.hosts.task_artifacts import OwnedArtifactWrites
                assert type(kernel.spill.writes) is OwnedArtifactWrites
                assert kernel.spill.writes._artifacts is host.artifacts
                # S4b: the task artifact guard holds that port, and the task mutation fence publishes
                # through the same guard (one unit with the files row).
                guard = kernel.composer._task_artifacts
                assert type(guard).__name__ == "GuardedTaskArtifacts"
                assert type(guard._writes) is OwnedArtifactWrites and guard._writes._artifacts is host.artifacts
                assert kernel.composer._tasks.blobs is guard
                run_id = await run_one(kernel, who)
                result = await kernel.runtime.result(run_id, who)
                stored = await fetch(host, "SELECT name FROM artifacts WHERE run_id = :r", r=run_id)
                intents = await fetch(host, "SELECT blob_name, state, workspace_id FROM artifact_write_intents "
                                            "WHERE run_id = :r", r=run_id)
                return {"result": result, "stored": stored, "intents": intents}

    with restored_imports():
        put_client_on_path(root)
        seen = run_async(scenario())
    assert seen["result"].status is RunStatus.COMPLETED
    [stored] = seen["stored"]
    assert (settings.artifacts_dir / stored["name"]).is_file(), "the bytes are in the host's artifact store"
    assert PERSISTED_OUTPUT_TAG in census.requests[1].body.decode(), "the model got the block, not the result"
    [intent] = seen["intents"]
    assert (intent["blob_name"], intent["state"], intent["workspace_id"]) == (stored["name"], "published", None)


# --- open_kernel: what it holds, and its release ------------------------------------------------------------


def _relay_tasks() -> list[asyncio.Task[Any]]:
    return [task for task in asyncio.all_tasks() if task.get_name() == wiring.RELAY_TASK_NAME]


@postgres
@pytest.mark.parametrize("ending", ["clean-exit", "body-fails", "start-fails"])
def test_open_kernel_releases_everything_on_exit_and_on_failed_start(
    ending: str, wiring_db: PgSchema, tmp_path: Path, host_client: type[RecordingClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a clean exit, on a failure in the block and on a start that fails part-way (the runtime, after the HTTP
    client and the composer's register): no task is left, the relay has stopped before the engine is closed (no
    connection checked out once the block ends), the HTTP client is closed, and the server holds no connection
    of the host's after `bootstrap` ends."""
    root = copy_client(tmp_path)
    app = app_name()
    settings = settings_for(wiring_db, tmp_path, root, app=app)
    host_client.transport = CensusTransport("anthropic", [])
    if ending == "start-fails":

        def runtime_fails(**kwargs: Any) -> Any:
            raise RuntimeError("the runtime failed")

        monkeypatch.setattr(wiring, "Runtime", runtime_fails)

    async def scenario() -> dict[str, Any]:
        seen: dict[str, Any] = {}
        before = set(asyncio.all_tasks())
        async with bootstrap(settings, secrets=key_secrets()) as host:
            try:
                async with open_kernel(host, load_client(root, "dev")):
                    seen["relays"] = _relay_tasks()
                    seen["open"] = [not client.is_closed for client in host_client.made]
                    await asyncio.sleep(0.2)  # the relay makes a pass
                    if ending == "body-fails":
                        raise RuntimeError("the body failed")
            except RuntimeError as error:
                seen["error"] = str(error)
            seen["left"] = set(asyncio.all_tasks()) - before
            seen["checked_out"] = host.engine.pool.checkedout()
        return seen

    with restored_imports():
        put_client_on_path(root)
        seen = run_async(scenario())
    assert seen.get("error") == {"clean-exit": None, "body-fails": "the body failed", "start-fails": "the runtime failed"}[ending]
    if ending != "start-fails":
        assert seen["open"] == [True], "one HTTP client, open while the kernel is"
        [relay] = seen["relays"]
        assert relay.done(), "the relay stopped when the block ended"
    assert seen["left"] == set(), "no task is left"
    assert seen["checked_out"] == 0, "the relay gave its connections back before the engine is closed"
    [client] = host_client.made
    assert client.is_closed
    wait_until(lambda: open_connections(wiring_db, app) == 0, "the server to see the connections closed")


@postgres
def test_open_kernel_shares_one_http_client_and_closes_it(
    wiring_db: PgSchema, tmp_path: Path, host_client: type[RecordingClient]
) -> None:
    """Given no `http_client`, `open_kernel` makes one, with the pool limits and the redirect following the SDKs'
    own clients have and httpx's default timeout object so the SDK keeps its own timeout; two runs (two
    assembles) send through it, and it is closed when the block ends."""
    root = copy_client(tmp_path)
    settings = settings_for(wiring_db, tmp_path, root)
    census = CensusTransport("anthropic", [Text("first"), Text("second")])
    host_client.transport = census
    who = principal(settings.client_id)

    async def scenario() -> list[RunStatus]:
        async with bootstrap(settings, secrets=key_secrets()) as host:
            async with open_kernel(host, load_client(root, "dev")) as kernel:
                assert kernel.http_client is host_client.made[0]
                statuses = []
                for _ in range(2):
                    run_id = await run_one(kernel, who)
                    statuses.append((await kernel.runtime.result(run_id, who)).status)
                assert not kernel.http_client.is_closed
                return statuses

    with restored_imports():
        put_client_on_path(root)
        statuses = run_async(scenario())
    assert statuses == [RunStatus.COMPLETED, RunStatus.COMPLETED]
    assert len(census.requests) == 2, "both runs sent through the one client"
    [client] = host_client.made
    assert client.is_closed
    # Before 02.42a each SDK made its own client, with redirects followed and pools of 1000 and 100
    # (anthropic/_base_client.py:_DefaultAsyncHttpxClient L1625-1629, _constants.py L11; openai the same, L1421-1425).
    # httpx's own defaults are no redirects and 100 and 20.
    assert client.follow_redirects is True
    assert client.given["limits"] == httpx.Limits(max_connections=1000, max_keepalive_connections=100)
    # httpx's default timeout: the SDK adopts a client's timeout only when it differs from this one
    # (`AsyncAPIClient.__init__`, _base_client.py L1747).
    assert client.timeout == httpx.Timeout(5.0) and "timeout" not in client.given
    # The SDK's own timeout, Timeout(600, connect=5), each phase capped by the gateway at the run's time left
    # (`gateway/model.py:_bounded_timeout`; the example's active time is 120 s). Had the client imposed httpx's
    # default, Timeout(5), every phase would be 5. The read phase is also capped at the stale read timeout (
    # 180 s here), which is above the time left, so it shows in `test_an_attempt_reads_for_at_most_the_stale_timeout`.
    timeout = census.requests[0].timeout
    assert timeout["connect"] == 5.0, timeout
    assert all(100.0 < timeout[phase] <= 120.0 for phase in ("read", "write", "pool")), timeout


def test_stop_relay_waits_for_the_relay_even_when_its_caller_is_cancelled() -> None:
    """The caller that stops the relay is cancelled while the relay is still releasing its lock (it was cancelled
    first): the stop does not return, so the engine is not disposed under the release, until the relay is done; then
    the caller's cancel goes on. No timing: the loop is yielded to a fixed number of times, never slept on."""

    async def scenario() -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        stop, release, releasing, order = asyncio.Event(), asyncio.Event(), asyncio.Event(), []

        async def relay() -> None:
            try:
                await asyncio.Event().wait()  # between passes
            except asyncio.CancelledError:
                releasing.set()
                await release.wait()  # the lock is given back (a round trip to the database)
                order.append("relay released its lock")
                raise

        task = loop.create_task(relay())
        await asyncio.sleep(0)  # the relay is waiting
        stopper = loop.create_task(wiring._stop_relay(stop, task))
        await releasing.wait()  # `_stop_relay` cancelled the relay, which is now releasing, and `_stop_relay` waits
        stopper.cancel()  # the caller is cancelled
        for _ in range(10):
            await asyncio.sleep(0)
        seen: dict[str, Any] = {"stop_set": stop.is_set(), "done_while_releasing": stopper.done()}
        release.set()
        try:
            await stopper
        except asyncio.CancelledError:
            order.append("the caller's cancel went on")
        seen.update(order=order, relay_done=task.done(), stopper_cancelled=stopper.cancelled())
        return seen

    seen = run_async(scenario())
    assert seen["stop_set"] is True
    assert seen["done_while_releasing"] is False, "the stop returned while the relay was still releasing its lock"
    assert seen["order"] == ["relay released its lock", "the caller's cancel went on"]
    assert seen["relay_done"] is True and seen["stopper_cancelled"] is True


# --- the client's files and the settings that name them -------------------------------------------------------


def test_host_settings_refuse_a_missing_client_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, never_ready: None
) -> None:
    """The client's root is `AGENTOGAMI_CLIENT_ROOT` (the working directory by default) and its environment
    `AGENTOGAMI_ENV` (`dev` by default, a plain name). A missing `agent.yaml` or `deploy/<env>.yaml`, and a deploy
    file of another environment, stop `python -m agentogami.hosts` before any database, with exit 2 and one line
    naming the file or the variable."""
    environ = {"AGENTOGAMI_DATABASE_URL": NEVER_PRINTED, "AGENTOGAMI_CLIENT_ID": "c1",
               "AGENTOGAMI_ARTIFACTS_DIR": str(tmp_path / "blobs")}
    monkeypatch.chdir(tmp_path)
    defaults = HostSettings.from_env(environ)
    assert (defaults.client_root, defaults.env) == (Path.cwd(), "dev")
    given = HostSettings.from_env({**environ, "AGENTOGAMI_CLIENT_ROOT": "acme", "AGENTOGAMI_ENV": "prod"})
    assert (given.client_root, given.env) == (tmp_path / "acme", "prod")
    for bad in ("../prod", "dev/x", "-dev"):
        with pytest.raises(SettingsError) as refused:
            HostSettings.from_env({**environ, "AGENTOGAMI_ENV": bad})
        assert refused.value.variable == "AGENTOGAMI_ENV"
        assert bad not in str(refused.value)

    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(ClientFileMissing) as missing:
        load_client(empty, "dev")
    assert missing.value.file == "agent.yaml" and isinstance(missing.value, FileNotFoundError)
    root = copy_client(tmp_path)
    with pytest.raises(ClientFileMissing) as missing:
        load_client(root, "prod")
    assert missing.value.file == "deploy/prod.yaml"

    for where, env, named in ((empty, "dev", "agent.yaml"), (root, "prod", "deploy/prod.yaml")):
        with restored_imports():
            assert main({**environ, "AGENTOGAMI_CLIENT_ROOT": str(where), "AGENTOGAMI_ENV": env}) == 2
        line = one_line(capsys.readouterr().err)
        assert named in line and "AGENTOGAMI_CLIENT_ROOT" in line
        assert "never-printed" not in line

    # deploy/prod.yaml that says `environment: dev`: prod's rules would never be applied to it
    (root / "deploy" / "prod.yaml").write_text((root / "deploy" / "dev.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    with restored_imports():
        assert main({**environ, "AGENTOGAMI_CLIENT_ROOT": str(root), "AGENTOGAMI_ENV": "prod"}) == 2
    line = one_line(capsys.readouterr().err)
    assert "AGENTOGAMI_ENV" in line and "environment" in line


# --- the spend rule and the validation gaps (C10) ---------------------------------------------------------


def _wheres(problems: list[str]) -> list[str]:
    return [problem.partition(":")[0] for problem in problems]


def test_spend_check_refuses_missing_per_run_in_dev(tmp_path: Path) -> None:
    """A missing `budget.per_run`, or a missing `currency`, is refused in every environment, `dev`
    included (design section 9.1 L921 allows `unlimited` in dev only explicitly, and the schema cannot write it);
    `per_deployment_day` stays required outside dev only. `validate` reports each, on the example without its
    budget."""
    assert _wheres(check_spend(BudgetSpec(currency="USD"), "dev")) == ["budget.per_run"]
    no_currency = BudgetSpec.model_construct(  # the schema refuses an amount without its currency
        mode=BudgetMode.BRAKE, currency=None, per_run=Decimal("0.5"), per_deployment_day=None
    )
    assert _wheres(check_spend(no_currency, "dev")) == ["budget.currency"]
    assert _wheres(check_spend(BudgetSpec(), "dev")) == ["budget.per_run", "budget.currency"]
    assert check_spend(BudgetSpec(currency="USD", per_run=Decimal("0.5")), "dev") == []
    for env in ("test", "prod", "staging"):
        assert _wheres(check_spend(BudgetSpec(), env)) == ["budget.per_run", "budget.currency", "budget.per_deployment_day"]

    root = copy_client(tmp_path)
    edit_yaml(root / "agent.yaml", lambda spec: spec.pop("budget"))
    with restored_imports():
        put_client_on_path(root)
        client = load_client(root, "dev")
        report = validate(client.spec, client.deploy)
    assert [(refusal.rule, refusal.where) for refusal in report.refusals] == [
        ("spend", "budget.per_run"), ("spend", "budget.currency")
    ]
    assert all("only dev may go without" not in (refusal.hint or "") for refusal in report.refusals)


def test_validate_refuses_zero_deadline_and_principal_day_without_currency(tmp_path: Path) -> None:
    """Two specs that passed `validate` and crashed only at boot (C10): a `deadline` of 0 (the root scope refuses
    it), and a deploy file whose `budget.principal_day` is not in the budget's currency (the period allowances
    refuse it). `validate` now refuses both, each with its rule and where."""
    root = copy_client(tmp_path)
    edit_yaml(root / "agent.yaml", lambda spec: spec["limits"]["per_run"].update(deadline="0s"))
    edit_yaml(root / "deploy" / "dev.yaml", lambda deploy: deploy.update(
        budget={"principal_day": {"amount": 1_000_000, "currency": "EUR"}}
    ))
    with restored_imports():
        put_client_on_path(root)
        client = load_client(root, "dev")
        report = validate(client.spec, client.deploy)
    assert [(refusal.rule, refusal.where) for refusal in report.refusals] == [
        ("currency", "budget"), ("zero-deadline", "limits.per_run.deadline")
    ]
    currency, deadline = report.refusals
    assert "EUR" in currency.message and "USD" in currency.message
    assert currency.hint is not None and "principal_day" in currency.hint
    assert "0" in deadline.message

    edit_yaml(root / "agent.yaml", lambda spec: spec["limits"]["per_run"].update(deadline="30m"))
    edit_yaml(root / "deploy" / "dev.yaml", lambda deploy: deploy["budget"]["principal_day"].update(currency="USD"))
    with restored_imports():
        put_client_on_path(root)
        client = load_client(root, "dev")
        assert validate(client.spec, client.deploy).ok


# --- the process entry: one line per refusal ------------------------------------------------------------------------


def test_host_main_refuses_a_bad_spec_before_it_touches_the_database(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, never_ready: None
) -> None:
    """A spec `validate` refuses stops `python -m agentogami.hosts` with exit 2 and one line naming where, before the
    database: with the database down the operator is told about the spec first, not after fixing the database. No
    engine is made, so no connection is tried."""
    root = copy_client(tmp_path)
    edit_yaml(root / "agent.yaml", lambda spec: spec.pop("budget"))
    attempts: list[str] = []

    def no_engine(url: Any, **kwargs: Any) -> Any:
        attempts.append("engine")
        raise AssertionError("the database was reached for before the spec was validated")

    monkeypatch.setattr(bootstrap_module, "make_engine", no_engine)
    environ = {"AGENTOGAMI_DATABASE_URL": NEVER_PRINTED, "AGENTOGAMI_CLIENT_ID": "c1",
               "AGENTOGAMI_CLIENT_ROOT": str(root), "AGENTOGAMI_ARTIFACTS_DIR": str(tmp_path / "blobs"), KEY_VARIABLE: FAKE_KEY}
    with restored_imports():
        assert main(environ) == 2
    line = one_line(capsys.readouterr().err)
    assert line.startswith("agentogami: cannot start: ")
    assert "budget.per_run" in line and "budget.currency" in line and "agentogami check" in line
    assert "never-printed" not in line and FAKE_KEY not in line
    assert attempts == []


@pytest.mark.parametrize(
    ("source", "named", "not_named"),
    [
        ("url-variable", "the URL from AGENTOGAMI_DATABASE_URL", ["AGENTOGAMI_DATABASE_URL_SECRET", "postgres_dsn"]),
        ("secret-variable", "the URL from AGENTOGAMI_DATABASE_URL_SECRET", ["postgres_dsn"]),
        ("deploy-file", "the URL from the deploy file's state.postgres_dsn", ["AGENTOGAMI_DATABASE_URL"]),
    ],
    ids=["url-variable", "secret-variable", "deploy-file"],
)
def test_host_main_database_line_names_where_the_url_came_from(
    source: str, named: str, not_named: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch, never_ready: None,
) -> None:
    """The database does not answer (port 1): the one line, exit 1, names the source the URL was read from, which
    is the URL variable, the secret variable or the deploy file's `state.postgres_dsn` (the order the host reads
    them in), and never the URL or its password."""
    monkeypatch.setattr(bootstrap_module, "DATABASE_CONNECT_TIMEOUT_S", 1.0)
    environ = {"AGENTOGAMI_CLIENT_ID": "c1", "AGENTOGAMI_CLIENT_ROOT": str(copy_client(tmp_path)),
               "AGENTOGAMI_ARTIFACTS_DIR": str(tmp_path / "blobs"), KEY_VARIABLE: FAKE_KEY}
    if source == "url-variable":
        environ["AGENTOGAMI_DATABASE_URL"] = NEVER_PRINTED
    elif source == "secret-variable":
        environ["AGENTOGAMI_DATABASE_URL_SECRET"] = "primary-database"
        environ[variable_for(SecretRef(secret="primary-database"))] = NEVER_PRINTED
    else:
        environ[DSN_VARIABLE] = NEVER_PRINTED
    with restored_imports():
        assert main(environ) == 1
    line = one_line(capsys.readouterr().err)
    assert line.startswith("agentogami: cannot start: the database did not answer")
    assert named in line
    for other in not_named:
        assert other not in line
    assert "never-printed" not in line and NEVER_PRINTED not in line


@postgres
@pytest.mark.parametrize(
    ("case", "code", "named"),
    [
        ("spec-rejected", 2, ["budget.per_run", "agentogami check"]),
        ("dsn-secret-unavailable", 2, ["assist-minimal/dev/postgres-dsn", DSN_VARIABLE]),
        ("key-secret-unavailable", 2, ["assist-minimal/dev/anthropic", KEY_VARIABLE]),
        ("profile-not-built", 2, ["assist profile"]),
        ("not-migrated", 1, ["not migrated"]),
        ("no-grants", 1, ["ProgrammingError", "42501"]),
    ],
)
def test_host_main_maps_config_and_database_errors_to_one_line(
    case: str, code: int, named: list[str], wiring_db: PgSchema, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch, never_ready: None,
) -> None:
    """Each refusal of a start is one line on stderr with no traceback and no value (no key, no URL), exit 2 for
    the configuration (the spec, a secret, a profile) and 1 for the database (one not migrated: the error
    `register` meets; any other error of the database, such as a role without grants, SQLSTATE 42501, which
    `register` raises too: the error's type and its SQLSTATE and nothing of the statement, its parameters or the
    driver's message)."""
    root = copy_client(tmp_path)
    url = database_url(wiring_db)
    environ = {
        "AGENTOGAMI_DATABASE_URL": url, "AGENTOGAMI_CLIENT_ID": new_id("client"), "AGENTOGAMI_CLIENT_ROOT": str(root),
        "AGENTOGAMI_ARTIFACTS_DIR": str(tmp_path / "blobs"), KEY_VARIABLE: FAKE_KEY,
    }
    if case == "spec-rejected":
        edit_yaml(root / "agent.yaml", lambda spec: spec.pop("budget"))
    elif case == "dsn-secret-unavailable":
        del environ["AGENTOGAMI_DATABASE_URL"]
    elif case == "key-secret-unavailable":
        del environ[KEY_VARIABLE]
    elif case == "profile-not-built":

        def no_profile(profile: Any) -> Any:
            raise ProfileNotBuilt(f"the {profile.value} profile has no file in the profiles folder")

        monkeypatch.setattr(wiring, "load_profile", no_profile)
    elif case == "no-grants":

        async def refused(self: Any, spec: Any) -> Any:
            raise sa_exc.ProgrammingError(
                "INSERT INTO spec_snapshots (statement_needle) VALUES (%(p)s)", {"p": "parameter-needle"},
                psycopg_errors.InsufficientPrivilege("permission denied for table driver-needle"),
            )

        monkeypatch.setattr(wiring.Composer, "register", refused)

    def start() -> int:
        with restored_imports():
            return main(environ)

    if case == "not-migrated":
        with isolated_schema(wiring_db.url) as empty:
            url = environ["AGENTOGAMI_DATABASE_URL"] = database_url(empty)
            exit_code = start()
    else:
        exit_code = start()
    line = one_line(capsys.readouterr().err)
    assert exit_code == code, line
    assert line.startswith("agentogami: cannot start: ")
    for name in named:
        assert name in line
    assert FAKE_KEY not in line and url not in line
    for needle in ("spec_snapshots", "statement_needle", "parameter-needle", "driver-needle", "INSERT"):
        assert needle not in line
