"""03.18 B4/P1: real kills at design 8.4, durable effects and actual scanner.

F4: "Re-send only if every step carries its own key; otherwise `unknown`".
This idempotent fixture keys both steps; partial reconcilable cannot prove all.
"""
from contextlib import contextmanager
import json
import os
from pathlib import Path

from agentogami.contracts import RunStatus
from agentogami.hosts.scanner import Scanner
from agentogami.kernel.state import tables
from agentogami.testing.faults import kill_at_barrier, spawn_child
from agentogami.testing.reference.harness import _store_for
from agentogami.testing.conformance._crash_child import observe_provider
from agentogami.testing.conformance._crash_fixture import CrashKernel, binding, entries, rows

SCRIPT = """import os, sys, time
from pathlib import Path
started = time.monotonic()
def phase(name):
    line = f"B4 startup phase={name} elapsed={time.monotonic() - started:.6f} pid={os.getpid()}"
    print(line, file=sys.stderr, flush=True)
    with (Path(os.environ["B4_ROOT"]) / "startup").open("a", encoding="utf-8") as stream:
        stream.write(line + "\\n")
try:
    phase("import_crash_child")
    from agentogami.testing.conformance._crash_child import main
    phase("import_crash_fixture")
    from agentogami.testing.conformance._crash_fixture import journal
    phase("worker_journal")
    journal(Path(os.environ["B4_ROOT"]) / "worker", {"pid": os.getpid(), "parent_pid": os.getppid()})
    phase("main")
    main()
except BaseException as error:
    print(type(error).__name__ + ': ' + str(error)[:1000], file=sys.stderr, flush=True)
    raise SystemExit(2)
"""


def snapshot(kernel, run_id):
    async def read(engine):
        return {name: await rows(engine, getattr(tables, name), run_id)
                for name in ("runs", "operations", "approvals", "reservations", "outbox_events", "messages")}
    return kernel._on_store(read)


@contextmanager
def crashed_worker(schema, root, point, effect):
    """Reach an actual F boundary, hard-kill/reap, and expose the kernel before recovery.

    Reuse B4's approved setup and child hooks for spec 00 T00.4 (design 8.4).
    The startup journal identifies the interpreter behind a Windows venv launcher.
    """
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    kernel = CrashKernel(schema, root, effect, point)
    script = ((binding(effect).spec.name, {"record_id": "r-1"}),)
    async def begin(host):
        run_id = await kernel._admit(host, "update r-1", script, None)
        kernel.destination.run_id = run_id
        if effect != "READ":
            [lease] = await host.runtime.claim("b4-approval", 1)
            await host.runtime.execute(lease)
            result = await host.runtime.result(run_id, kernel.principal)
            assert result.status.value == "waiting_approval"
        return run_id
    try:
        with observe_provider(kernel):
            run_id = kernel._drive(begin)
            if effect != "READ":
                [approval] = snapshot(kernel, run_id)["approvals"]
                kernel.decide(approval["approval_id"], "approved", reviewer="reviewer-1")
            store = _store_for(schema)
            config = dict(schema=store.name, url=store.url.render_as_string(hide_password=False),
                client_id=kernel.client_id, run_id=run_id, clock=kernel.clock.now.isoformat(),
                point=point, effect=effect, script=script)
            (root / "child.json").write_text(json.dumps(config), encoding="utf-8")
            child = spawn_child(SCRIPT, env={"B4_ROOT": str(root)})
            kill_at_barrier(child, root / "barrier", what=f"B4 {point}/{effect}")
            yield kernel, run_id, child
    finally:
        kernel.close()


def check_crash_cell(schema, root, point, effect):
    """One independent cell; return physical and stored proof for P1."""
    root = Path(root)
    with crashed_worker(schema, root, point, effect) as (kernel, run_id, child):
            [proof] = entries(root / "barrier-proof")
            assert proof["point"] == point and proof["pid"] != os.getpid()
            before = snapshot(kernel, run_id)
            assert before["runs"][0]["status"] == "running"
            assert len(entries(root / "calls")) == (0 if point in {"F1", "F2"} else 1)
            assert len(entries(root / "effects")) == (0 if point in {"F1", "F2"} else 1)
            if point == "F4":
                assert [e["step"] for e in entries(root / "effects")] == [1], "F4 did not lose step two"
            returned = [p for m in before["messages"] for p in m["payload"]["parts"] if p["part_kind"] == "tool-return"]
            assert bool(returned) is (effect == "READ" and point == "F5")
            assert not any(e["results"] for e in entries(root / "provider")), "provider continued before kill"
            if effect == "READ":
                assert before["operations"] == before["approvals"] == []
                assert sum(e["type"] == "tool.audited" for e in before["outbox_events"]) == (0 if point == "F1" else 1)
            else:
                [operation], [approval] = before["operations"], before["approvals"]
                assert operation["status"] == ("awaiting_approval" if point == "F1" else
                    "succeeded" if point in {"F5", "F6"} else "admitted")
                assert approval["status"] == ("approved" if point == "F1" else "consumed")
                holds = [r for r in before["reservations"] if r["purpose"] == "tool"]
                assert len(holds) == (0 if point == "F1" else 1)
                if point in {"F2", "F3", "F4"}:
                    assert holds[0]["status"] == "held" and holds[0]["actual"] is None
            async def recover(host):
                scanner = Scanner(host.runtime, reconcile=host.recovery.reconcile_admitted)
                assert not (await scanner.scan_once()).recovered, "live lease was stolen"
                kernel.clock.advance(31)
                assert (await scanner.scan_once()).recovered == ((run_id, RunStatus.INTERRUPTED),)
                assert await host.runtime.claim("unrequested", 1) == []
                result = await host.runtime.result(run_id, kernel.principal)
                if result.status.value == "interrupted":
                    await host.runtime.resume(run_id, kernel.principal)
                    [lease] = await host.runtime.claim("b4-restarted", 1)
                    await host.runtime.execute(lease)
                    result = await host.runtime.result(run_id, kernel.principal)
                return result
            result = kernel._drive(recover)
            after = snapshot(kernel, run_id)
            calls, effects = entries(root / "calls"), entries(root / "effects")
            unknown = point in {"F2", "F3", "F4"} and (effect == "WRITE_UNSAFE" or
                (effect == "WRITE_RECONCILABLE" and point == "F4"))
            assert result.status.value == ("needs_reconciliation" if unknown else "completed")
            if effect == "READ":
                assert after["operations"] == []
                assert len(calls) == (2 if point in {"F3", "F4", "F6"} else 1)
                assert len(effects) == (3 if point == "F4" else len(calls))
                assert sum(e["type"] == "tool.audited" for e in after["outbox_events"]) == (
                    len(calls) + (1 if point == "F2" else 0)), "every READ invocation must have its audit"
            else:
                [operation], [approval] = after["operations"], after["approvals"]
                assert operation["status"] == ("unknown" if unknown else "succeeded")
                assert approval["status"] == "consumed"
                assert approval["revision"] == before["approvals"][0]["revision"] + (1 if point == "F1" else 0)
                assert not unknown or result.unresolved_operations == (operation["op_id"],)
                expected_calls = (0 if unknown and point == "F2" else
                    3 if effect == "WRITE_RECONCILABLE" and point == "F2" else
                    2 if point in {"F2", "F3", "F4"} and effect != "WRITE_UNSAFE" else 1)
                if point == "F2" and effect != "WRITE_UNSAFE":
                    expected_calls -= 1  # initial admission did not physically invoke
                assert len(calls) == expected_calls
                if point == "F2" and effect == "WRITE_RECONCILABLE":
                    assert [c["kind"] for c in calls] == ["lookup", "send"], "absence proof must precede resend"
                    assert calls[-1]["op_id"] == operation["op_id"] == before["operations"][0]["op_id"]
                assert len(effects) == (0 if unknown and point == "F2" else
                    2 if point == "F4" and effect == "WRITE_IDEMPOTENT" else 1)
                assert all(c["key"] == operation["idempotency_key"] for c in calls)
                if point == "F4" and effect == "WRITE_IDEMPOTENT":
                    assert [e["step"] for e in effects] == [1, 2], "step one duplicated"
                attempts = [e for e in after["outbox_events"] if e["type"] == "operation.attempt"]
                assert len(attempts) == len(calls) + (1 if point == "F2" else 0)
                assert len({e["attempt_id"] for e in attempts}) == len(attempts)
                assert all(any(e["attempt_id"] == c["attempt_id"] for e in attempts) for c in calls)
                reservations = [r for r in after["reservations"] if r["purpose"] in {"tool", "lookup"}]
                assert {r["attempt_id"] for r in reservations} == {e["attempt_id"] for e in attempts}
                if point in {"F2", "F3", "F4"}:
                    original = min(attempts, key=lambda e:e["seq"])["attempt_id"]
                    [held] = [r for r in after["reservations"] if r["attempt_id"] == original]
                    assert held["status"] == "held" and held["actual"] is None, "unknown usage refunded"
                if point in {"F5", "F6"}:
                    assert after["operations"] == before["operations"], "presentation rewrote receipt"
                assert sum(e["type"] == "operation.admitted" for e in after["outbox_events"]) == 1
                assert sum(e["type"] == "operation.outcome" for e in after["outbox_events"]) == 1
            assert len({c["token"] for c in calls}) == len(calls), "attempt reused dispatch token"
            assert all(c["committed_before_call"] for c in calls)
            assert "[tool interrupted]" not in json.dumps([m["payload"] for m in after["messages"]])
            if unknown:
                assert not any(p["part_kind"] == "tool-return" for m in after["messages"] for p in m["payload"]["parts"])
                assert not any(e["results"] for e in entries(root / "provider"))
            else:
                assert any(e["results"] for e in entries(root / "provider"))
            return {"run": result, "calls": calls, "effects": effects, "before": before, "after": after}
