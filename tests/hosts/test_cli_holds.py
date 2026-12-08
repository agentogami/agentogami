"""H1-07, `agentogami holds [ATTEMPT_ID --reason TEXT] [--env ENV] [--tenant TENANT] [--json]`, the operator's list
of holds of unknown usage and their release (design section 9.3 L953; `hosts/hold_release.py`).

The owner's team runs it on the host that reaches the database, as `reconcile` does. Without an attempt it lists the holds a
run that is no longer live still keeps: a cut stream's, whose usage nobody will report. With an attempt and a reason it
releases that one hold through the budget component, which records the decision, with the operator's name (`--operator`, the
OS user by default), as an event; without a reason it refuses and changes nothing. It refuses too the hold of a run that is
still live (its stream may still report) and an operator step's (a knowledge load's: it has no run and ends with its UTC day). The database is the budget tests' schema, with a hold made
by the real brake.
"""

from __future__ import annotations

import getpass
import json
import sys
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import inspect_golden_writer as writer
import pytest
from check_golden_writer import copy_example

_BUDGET_TESTS = str(Path(__file__).resolve().parents[1] / "kernel" / "budget")
if _BUDGET_TESTS not in sys.path:
    sys.path.insert(0, _BUDGET_TESTS)

from budget_harness import BudgetDb, RecordingEmit, make_budget, migrated_budget_db  # noqa: E402

from agentogami.contracts import Cost, ReservationPurpose  # noqa: E402
from agentogami.kernel.budget import Admitted, PeriodAllowances  # noqa: E402
from agentogami.testing.db import PgSchema  # noqa: E402

pytestmark = pytest.mark.postgres

NOW = datetime(2027, 3, 1, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(scope="module")
def db(pg_schema: PgSchema) -> Iterator[BudgetDb]:
    yield from migrated_budget_db(pg_schema)


@pytest.fixture
def client(tmp_path: Path) -> Path:
    return copy_example(tmp_path / "client")


def hold(db: BudgetDb, attempt_id: str, *, run_status: str) -> str:
    """A run of tenant `t1` that made one attempt of 0.30 USD and never settled it, then ended as `run_status`."""
    budget = make_budget(RecordingEmit(), allowances=PeriodAllowances(
        deployment_day=Cost(amount=9_000_000, currency="USD"), principal_day=Cost(amount=9_000_000, currency="USD")), now=NOW)
    run = db.seed_run(tenant_id="t1", subject_id="u-cli", lease_expires_at=NOW + timedelta(seconds=30), active_since=NOW)
    keys = budget.scope_keys(run.identity)
    admitted = db.in_uow(lambda uow: budget.admit(
        uow, attempt_id, keys, Cost(amount=300_000, currency="USD"), ReservationPurpose.MAIN, fence=run.fence,
        segment_id=run.segment_id, role="main", model="anthropic:claude-opus-4-6"), scope=run.scope)
    assert isinstance(admitted, Admitted)
    if run_status != "running":
        db.execute("UPDATE runs SET status = :status, lease_owner = NULL, lease_expires_at = NULL, active_since = NULL, "
                   "result = '{}'::jsonb WHERE run_id = :run", {"status": run_status, "run": run.run_id})
    return run.run_id


def cli(db: BudgetDb, client: Path, *args: str) -> tuple[int, str, str]:
    url = db.schema.url   # as the CLI reads it: the session's time zone pinned to UTC (PgSchema's note)
    url = url.update_query_dict({"options": f"{url.query['options']} -ctimezone=UTC"}).render_as_string(hide_password=False)
    environ = {"AGENTOGAMI_DATABASE_URL": url, "AGENTOGAMI_CLIENT_ID": "c1", "AGENTOGAMI_CLIENT_ROOT": str(client)}
    return writer.run_cli(["holds", *args, "--tenant", "t1"], environ)


def held_total(db: BudgetDb) -> int:
    [row] = db.execute("SELECT coalesce(sum(held), 0) AS held FROM reservations WHERE client_id = 'c1' AND tenant_id = 't1'")
    return row.held


def test_the_list_shows_the_holds_of_runs_that_ended_and_not_a_live_runs(db: BudgetDb, client: Path) -> None:
    ended = hold(db, "attempt-cli-ended", run_status="completed")
    live = hold(db, "attempt-cli-live", run_status="running")
    code, out, err = cli(db, client, "--json")
    assert (code, err) == (0, "")
    shown = {row["attempt_id"]: row for row in json.loads(out)}
    assert "attempt-cli-live" not in shown, live          # a live run's hold is a request in flight
    assert shown["attempt-cli-ended"]["run_id"] == ended
    assert (shown["attempt-cli-ended"]["held"], shown["attempt-cli-ended"]["currency"]) == (300_000, "USD")
    code, out, _ = cli(db, client)
    assert code == 0 and "attempt-cli-ended" in out and "attempt-cli-live" not in out


def test_a_release_with_a_reason_frees_the_hold_and_records_the_decision(db: BudgetDb, client: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(getpass, "getuser", lambda: "ops-anna")
    run_id = hold(db, "attempt-cli-free", run_status="failed")
    before = held_total(db)
    code, out, err = cli(db, client, "attempt-cli-free", "--reason", "stream cut at the proxy, nothing billed")
    assert (code, err) == (0, "")
    assert "attempt-cli-free" in out and "released" in out
    assert held_total(db) == before - 300_000
    [event] = db.execute("SELECT payload FROM outbox_events WHERE run_id = :run AND type = 'hold.released'", {"run": run_id})
    assert event.payload == {"released": 300_000, "currency": "USD", "operator": "ops-anna",
                             "reason": "stream cut at the proxy, nothing billed"}, "who released it: the OS user by default"
    assert all(row["attempt_id"] != "attempt-cli-free" for row in json.loads(cli(db, client, "--json")[1]))   # nothing is held


def test_the_operator_is_named_with_the_option(db: BudgetDb, client: Path) -> None:
    run_id = hold(db, "attempt-cli-named", run_status="failed")
    code, _, err = cli(db, client, "attempt-cli-named", "--reason", "cut", "--operator", "  bob  ")
    assert (code, err) == (0, "")
    [event] = db.execute("SELECT payload FROM outbox_events WHERE run_id = :run AND type = 'hold.released'", {"run": run_id})
    assert event.payload["operator"] == "bob"
    other = hold(db, "attempt-cli-blankop", run_status="failed")
    code, out, err = cli(db, client, "attempt-cli-blankop", "--reason", "cut", "--operator", "   ")
    assert code == 2 and out == "" and "operator" in err
    assert db.execute("SELECT 1 FROM outbox_events WHERE run_id = :run AND type = 'hold.released'", {"run": other}) == []


def test_the_hold_of_a_run_that_is_still_live_is_not_released(db: BudgetDb, client: Path) -> None:
    """A live run's attempt may be a request in flight whose usage the stream is about to report: the command refuses it, in one
    line that says why, and changes nothing. The same attempt is released once its run has ended."""
    run_id = hold(db, "attempt-cli-inflight", run_status="running")
    before = held_total(db)
    code, out, err = cli(db, client, "attempt-cli-inflight", "--reason", "looks cut")
    assert (code, out) == (1, "") and err.count("\n") == 1 and "still running" in err and "Traceback" not in err
    assert held_total(db) == before
    assert db.execute("SELECT 1 FROM outbox_events WHERE run_id = :run AND type = 'hold.released'", {"run": run_id}) == []
    db.execute("UPDATE runs SET status = 'failed', lease_owner = NULL, lease_expires_at = NULL, active_since = NULL, "
               "result = '{}'::jsonb WHERE run_id = :run", {"run": run_id})
    assert cli(db, client, "attempt-cli-inflight", "--reason", "the run ended; its stream was cut")[0] == 0
    assert held_total(db) == before - 300_000


def test_a_knowledge_load_hold_is_not_released_here_and_the_line_says_why(db: BudgetDb, client: Path) -> None:
    """A2-07: an operator step's attempt has no run to hold a `hold.released` event, and its tiny hold ends with the UTC day: the
    line says so, instead of "no such attempt"."""
    from agentogami.contracts import Principal, PrincipalKind
    from agentogami.kernel.budget.operator import OperatorAttempts
    from agentogami.kernel.state import SqlUnitOfWorkFactory
    operator = Principal(client_id="c1", tenant_id="t1", subject_id="cli", kind=PrincipalKind.SERVICE, scopes=frozenset())

    async def admit(engine):
        step = OperatorAttempts(SqlUnitOfWorkFactory(engine), operator, allowances=PeriodAllowances(
            deployment_day=Cost(amount=9_000_000, currency="USD"), principal_day=Cost(amount=9_000_000, currency="USD")),
            limit=Cost(amount=5_000_000, currency="USD"), step="knowledge-load")
        return await step.admit(Cost(amount=1_000, currency="USD"), model="embed")
    attempt = db.run(admit)
    before = held_total(db)
    code, out, err = cli(db, client, attempt, "--reason", "load cut")
    assert (code, out) == (1, "") and err.count("\n") == 1 and "UTC day" in err and "operator step" in err
    assert "no such attempt" not in err
    assert held_total(db) == before


def test_the_help_says_the_client_can_read_the_reason(db: BudgetDb, client: Path) -> None:
    """The reason rides on the run's `hold.released` event, which the client who owns the run reads from its events route."""
    code, out, _ = cli(db, client, "--help")
    assert code == 0 and "client" in " ".join(out.split()) and "reason" in out


def test_a_release_without_a_reason_is_refused_and_changes_nothing(db: BudgetDb, client: Path) -> None:
    run_id = hold(db, "attempt-cli-noreason", run_status="failed")
    before = held_total(db)
    for args in (("attempt-cli-noreason",), ("attempt-cli-noreason", "--reason", "   ")):
        code, out, err = cli(db, client, *args)
        assert code == 2 and out == "" and "--reason" in err
    assert held_total(db) == before
    assert db.execute("SELECT 1 FROM outbox_events WHERE run_id = :run AND type = 'hold.released'", {"run": run_id}) == []


def test_an_attempt_that_is_not_there_is_one_line(db: BudgetDb, client: Path) -> None:
    code, out, err = cli(db, client, "attempt-cli-nobody", "--reason", "cut")
    assert (code, out) == (1, "") and err.count("\n") == 1 and "Traceback" not in err
