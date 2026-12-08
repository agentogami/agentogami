"""T02.30, the concurrent starts (runtime-hosts.md section 6, T02.30's fault case: "two connections racing on
one session"; I10; design section 14 #21).

04.39 serializes first-message ownership before run-row locks. Each round meets
both real connections after request reservation and before that serialization
point. One run wins; the loser retains the same I10 conflict or hidden-owner refusal,
and rolls its request back. The partial unique index remains the backstop.
The concurrent dedupe case (the same key, one start waiting on the other's `run_requests` row) is in
`test_runtime_start.py`.

The last test plants the other race, an ownership read that ran before the owner's first run committed: the
locked row, not that read, decides who owns the session.
"""

from __future__ import annotations

import asyncio
import traceback
from typing import Any

import pytest
from runtime_harness import GATE_TIMEOUT_S, Ports, RuntimeDb, make_runtime, principal
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import Conflict, ConflictKind, NotFound, Principal, RunStatus
from agentogami.kernel.state import RunRepository

pytestmark = pytest.mark.postgres

ROUNDS = 12


def race_two_starts(db: RuntimeDb, starts: list[tuple[Principal, str]], session_id: str) -> list[Any]:
    """Two starts on `session_id`, each `(principal, request_key)`, on two connections, released together
    once both are inside their transactions; both outcomes, an exception as a value."""

    async def go(engine: AsyncEngine) -> list[Any]:
        arrived, both_in = [0], asyncio.Event()

        async def rendezvous() -> None:
            arrived[0] += 1
            if arrived[0] == len(starts):
                both_in.set()
            await asyncio.wait_for(both_in.wait(), timeout=GATE_TIMEOUT_S)

        runtimes = []
        for _ in starts:
            ports = Ports()
            runtime = make_runtime(engine, ports)
            reserve = runtime._reserve

            async def reserved(uow, request, run_id, original=reserve):
                result = await original(uow, request, run_id)
                await rendezvous()  # 04.39: before conversation serialization, on real connections
                return result

            runtime._reserve = reserved
            runtimes.append(runtime)
        return list(await asyncio.wait_for(asyncio.gather(
            *(runtime.start(who, session_id, f"hello from {key}", key) for runtime, (who, key) in zip(runtimes, starts)),
            return_exceptions=True,
        ), timeout=GATE_TIMEOUT_S * 2))

    return db.run(go)


def test_concurrent_starts_one_run_per_session(runtime_db: RuntimeDb) -> None:
    """I10: two connections race different request keys on one empty session. In every round exactly one
    run is admitted, and the other start is `Conflict(session_busy)` naming that run, `admitted`; never a
    second run, and never a raw `IntegrityError`. The loser's request key is not kept either."""
    for round_ in range(ROUNDS):
        who, session_id = principal(runtime_db.new_id("user")), runtime_db.new_id("session")

        outcomes = race_two_starts(runtime_db, [(who, "k-a"), (who, "k-b")], session_id)

        [winner] = [outcome for outcome in outcomes if isinstance(outcome, str)]
        [loser] = [outcome for outcome in outcomes if not isinstance(outcome, str)]
        assert isinstance(loser, Conflict), (round_, loser)
        assert (loser.kind, loser.active_run_id, loser.status) == (
            ConflictKind.SESSION_BUSY, winner, RunStatus.ADMITTED
        ), round_
        assert [row["run_id"] for row in runtime_db.runs_in(session_id)] == [winner], round_
        assert [row["run_id"] for row in runtime_db.requests(who.subject_id)] == [winner], round_


def test_concurrent_start_by_another_subject_is_not_found(runtime_db: RuntimeDb) -> None:
    """under the I10 race: two subjects start on one new session at once. The one whose run is
    admitted owns the session; the other start is `NotFound`, the same answer it would get a moment later,
    and never a `session_busy` that names the owner's run and its status."""
    for round_ in range(ROUNDS):
        first, second = principal(runtime_db.new_id("one")), principal(runtime_db.new_id("two"))
        session_id = runtime_db.new_id("session")

        outcomes = race_two_starts(runtime_db, [(first, "k-1"), (second, "k-1")], session_id)

        [winner] = [outcome for outcome in outcomes if isinstance(outcome, str)]
        [loser] = [outcome for outcome in outcomes if not isinstance(outcome, str)]
        assert isinstance(loser, NotFound), (round_, loser)
        assert winner not in str(loser), round_
        assert [row["run_id"] for row in runtime_db.runs_in(session_id)] == [winner], round_


@pytest.mark.parametrize("supersede", [False, True])
@pytest.mark.parametrize("status", ["admitted", "running", "waiting_approval", "interrupted", "needs_reconciliation"])
def test_the_locked_run_decides_ownership_not_the_earlier_read(
    runtime_db: RuntimeDb, ports: Ports, monkeypatch: pytest.MonkeyPatch, status: str, supersede: bool
) -> None:
    """(the locked row decides). The ownership read takes no lock, so it can run before the owner's
    first run commits and see no session at all, while the locking read that follows finds that run. The
    race is planted by making the ownership read answer as it would have a moment earlier (no run). The
    other subject's start, with or without `supersede`, is then `NotFound` at the locked row: never the
    `Conflict(cancel_first)` or `Conflict(resolve_first)` that names the owner's run and its status, and
    never a cancel of an `interrupted` or `waiting_approval` run that is not theirs; nothing is written and
    no port is called."""
    owner, other = principal(runtime_db.new_id("owner")), principal(runtime_db.new_id("other"))
    session_id = runtime_db.new_id("session")
    owned = runtime_db.seed_run(session_id, status, subject_id=owner.subject_id)
    before = runtime_db.snapshot()

    async def read_before_the_owners_run_committed(self: RunRepository, session_id: str) -> None:
        return None

    monkeypatch.setattr(RunRepository, "session_holder", read_before_the_owners_run_committed)

    with pytest.raises(NotFound) as refused:
        runtime_db.start(other, session_id, "theirs", "k-1", supersede=supersede, ports=ports)

    assert owned not in "".join(traceback.format_exception(refused.value)), "the run is named nowhere in the error"
    assert status not in str(refused.value)
    assert runtime_db.snapshot() == before
    assert (ports.rejector.calls, ports.root_scope.calls, ports.emit.drafts) == ([], [], [])
