"""02.45, the one read behind `Runtime.inspect` and `agentogami inspect` (runtime-hosts.md section 5 rows 02.34 and 02.45;
design section 7.1 L585).

`inspection.read_inspection(units, actor, run_id)` is the operator's read of one run: the `runs` row, its segments, the
root run's usage and its events, in one read-only unit of the actor's client and tenant. `Runtime.inspect` delegates to
it, so the route's body (02.42) and the CLI's output (02.45) are one query, never two that could drift apart. The
behaviour of `inspect` itself (the scope, 's single `NotFound`, the record's shape) is `test_runtime_cancel.py`'s.
"""

from __future__ import annotations

import pytest
from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelRequest, UserPromptPart
from runtime_harness import Ports, RuntimeDb, make_runtime, new_id, principal, run_values
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import CONTRACTS_VERSION, IncompatibleContract, NotFound
from agentogami.hosts.inspect_run import render_inspection_json, render_inspection_text
from agentogami.kernel.runtime import OPERATOR_SCOPE, RunInspection
from agentogami.kernel.runtime.inspection import read_inspection
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.kernel.state.repositories import run_from_row

pytestmark = pytest.mark.postgres


def test_runtime_inspect_and_read_inspection_return_equal_records(runtime_db: RuntimeDb) -> None:
    """For the same run, `Runtime.inspect` and `read_inspection` on the same units return equal records: the run, its
    segment, its usage and its three events (admitted, claimed, segment started). The function refuses an actor without
    the operator scope, and another tenant's, with the same `NotFound` text `inspect` gives."""
    client = new_id("client")
    owner = principal(client_id=client)
    operator = principal("ops-1", client_id=client, scopes=frozenset({OPERATOR_SCOPE}))

    async def scenario(engine: AsyncEngine) -> tuple[RunInspection, RunInspection, dict[str, str]]:
        runtime = make_runtime(engine, Ports(), client_id=client)
        run_id = await runtime.start(owner, new_id("session"), "hello", new_id("key"))
        await runtime.claim("worker-a", 1)
        units = SqlUnitOfWorkFactory(engine)
        refused: dict[str, str] = {}
        for name, who in [
            ("no-scope", owner),
            ("another-tenant", principal("ops-1", client_id=client, tenant_id="t2", scopes=operator.scopes)),
        ]:
            with pytest.raises(NotFound) as caught:
                await read_inspection(units, who, run_id)
            with pytest.raises(NotFound) as through_runtime:
                await runtime.inspect(run_id, who)
            assert str(caught.value) == str(through_runtime.value)
            refused[name] = str(caught.value)
        return await runtime.inspect(run_id, operator), await read_inspection(units, operator, run_id), refused

    via_runtime, direct, refused = runtime_db.run(scenario)

    assert via_runtime == direct
    assert [event.type.value for event in direct.events] == ["run.admitted", "run.claimed", "segment.started"]
    assert len(direct.segments) == 1
    assert set(refused.values()) == {f"no run {direct.run.run_id!r}"}


@pytest.mark.parametrize("source", ["run", "contributing session history"])
@pytest.mark.parametrize("kind, version, explanation", [
    ("unknown", None, "contract origin is unknown"),
    ("malformed", "private-invalid-origin", "contract origin is malformed"),
    ("major", "999.0.0", "contract origin is of a stored format this worker does not read"),
    ("unreadable", CONTRACTS_VERSION, "message format is unreadable by this worker"),
    ("readable", CONTRACTS_VERSION.split(".")[0] + ".0.0", None),
])
def test_inspection_explains_release_compatibility_before_resume_without_writes(
    runtime_db: RuntimeDb, source: str, kind: str, version: str | None, explanation: str | None,
) -> None:
    """05.47: diagnose the same origin/decoder facts that resume enforces, without changing any stored row.

    A foreign SDK label is provenance, not a refusal. Only completed history in this run's client, tenant and
    session contributes; an empty prior run has no message provenance to check. Denied operators learn nothing.
    """
    client, session = new_id("client"), new_id("session")
    owner = principal(client_id=client)
    operator = principal("ops", client_id=client, scopes=frozenset({OPERATOR_SCOPE}))
    run_id = runtime_db.run(lambda engine: make_runtime(engine, Ports(), client_id=client).start(
        owner, session, "hello", new_id("request")))
    runtime_db.execute(tables.runs.update().where(tables.runs.c.run_id == run_id).values(
        status="interrupted", generation=1))

    def history(*, status="completed", client_id=client, tenant_id="t1", session_id=session, stamp=None):
        row = run_values(session_id, status, client_id=client_id, tenant_id=tenant_id)
        row["contracts_version"] = stamp
        runtime_db.execute(insert(tables.runs).values(row))
        return row

    def store(row, *, unreadable=False):
        payload = ({"kind": "request", "parts": [{"part_kind": "private-unknown-part", "content": "private-message"}]}
                   if unreadable else ModelMessagesTypeAdapter.dump_python(
                       [ModelRequest(parts=[UserPromptPart("private-message")])], mode="json")[0])
        runtime_db.execute(insert(tables.messages).values(
            client_id=row["client_id"], tenant_id=row["tenant_id"], run_id=row["run_id"],
            session_id=row["session_id"], segment_id="synthetic-segment", idx=0,
            sdk_version="private-different-sdk-label", payload=payload))

    own = runtime_db.run_row(run_id)
    prior = history(stamp=CONTRACTS_VERSION)
    target = own if source == "run" else prior
    runtime_db.execute(tables.runs.update().where(tables.runs.c.run_id == target["run_id"]).values(
        contracts_version=version))
    if source == "run":
        store(own, unreadable=kind == "unreadable")
    store(prior, unreadable=kind == "unreadable" and source != "run")
    # Each would refuse if it were accidentally included. Even a completed run with unknown origin is irrelevant
    # when it has no messages; lifecycle._history joins contributing messages before checking provenance.
    history()
    for excluded in [history(client_id=new_id("client")), history(tenant_id="other-tenant"),
                     history(session_id=new_id("session")), history(status="failed")]:
        store(excluded, unreadable=True)

    expected_run = run_from_row(runtime_db.run_row(run_id))
    before = runtime_db.snapshot()
    expected = ("Compatible contract origin and readable message history." if explanation is None else
                f"Resume blocked: {source} {explanation}.")

    async def inspect(engine):
        units = SqlUnitOfWorkFactory(engine)
        for who in [owner, principal("ops", client_id=client, tenant_id="other", scopes=operator.scopes),
                    principal("ops", client_id=new_id("client"), scopes=operator.scopes)]:
            with pytest.raises(NotFound, match="no run"):
                await read_inspection(units, who, run_id)
        return await read_inspection(units, operator, run_id)

    seen = runtime_db.run(inspect)
    assert getattr(seen, "resume_compatibility", None) == expected
    assert seen.run == expected_run
    assert expected in render_inspection_json(seen)
    assert expected in render_inspection_text(seen)
    assert "private-" not in expected
    assert runtime_db.snapshot() == before
    resume = lambda engine: make_runtime(engine, Ports(), client_id=client).resume(run_id, owner)
    if explanation is not None:
        with pytest.raises(IncompatibleContract):
            runtime_db.run(resume)
        assert runtime_db.snapshot() == before
    else:
        runtime_db.run(resume)
        assert runtime_db.run_row(run_id)["resume_requested"] is True
