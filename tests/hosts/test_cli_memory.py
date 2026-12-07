"""`agentogami memory forget SUBJECT [--env ENV] [--tenant TENANT] [--json]`, the operator's erasure of one person's
memory (`hosts/memory_forget.py`, `PgMemoryStore.forget_person`): their files, receipts and conversation snapshots, in the
agent's own database. The agent-wide notes, every other person and other tenants are untouched. It runs where the database is
reached, as `holds` and `reconcile` do.
"""
from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import inspect_golden_writer as writer
import pytest
from check_golden_writer import copy_example

_BUDGET_TESTS = str(Path(__file__).resolve().parents[1] / "kernel" / "budget")
if _BUDGET_TESTS not in sys.path:
    sys.path.insert(0, _BUDGET_TESTS)

from budget_harness import BudgetDb, migrated_budget_db  # noqa: E402

from agentogami.capabilities.memory.pg_store import PgMemoryStore  # noqa: E402
from agentogami.contracts import Principal  # noqa: E402
from agentogami.kernel.state import SqlUnitOfWorkFactory  # noqa: E402
from agentogami.testing.db import PgSchema, run_async  # noqa: E402

pytestmark = pytest.mark.postgres


@pytest.fixture(scope="module")
def db(pg_schema: PgSchema) -> Iterator[BudgetDb]:
    yield from migrated_budget_db(pg_schema)


@pytest.fixture
def client(tmp_path: Path) -> Path:
    return copy_example(tmp_path / "client")


def who(subject: str, tenant: str = "t1") -> Principal:
    return Principal(client_id="c1", tenant_id=tenant, subject_id=subject, kind="user", scopes={"memory.read"})


def seed(db: BudgetDb, *people: tuple[str, str, str]) -> None:
    """(subject, tenant, text) -> a profile and a conversation snapshot each; plus nothing else."""
    async def go() -> None:
        engine = db.schema.engine()
        try:
            store = PgMemoryStore(SqlUnitOfWorkFactory(engine))
            async def ok() -> None:
                return None
            for subject, tenant, text in people:
                await store.memory_commit(who(subject, tenant), "user", "MEMORY.md", text, expected_version=None,
                    key="k-" + uuid4().hex, run_id="r", check=ok)
                await store.session_index(who(subject, tenant), "s-" + uuid4().hex[:6], check=ok)
        finally:
            await engine.dispose()
    run_async(go())


def remembered(db: BudgetDb, subject: str, tenant: str = "t1") -> str | None:
    async def go() -> str | None:
        engine = db.schema.engine()
        try:
            row = await PgMemoryStore(SqlUnitOfWorkFactory(engine)).memory_read(who(subject, tenant), "user", "MEMORY.md")
            return None if row is None else row["content"]
        finally:
            await engine.dispose()
    return run_async(go())


def cli(db: BudgetDb, client: Path, *args: str) -> tuple[int, str, str]:
    url = db.schema.url
    url = url.update_query_dict({"options": f"{url.query['options']} -ctimezone=UTC"}).render_as_string(hide_password=False)
    environ = {"AGENTOGAMI_DATABASE_URL": url, "AGENTOGAMI_CLIENT_ID": "c1", "AGENTOGAMI_CLIENT_ROOT": str(client)}
    return writer.run_cli(["memory", *args], environ)


def test_forget_erases_one_persons_memory_and_nothing_else(db: BudgetDb, client: Path) -> None:
    seed(db, ("widget-user:7", "t1", "Sara likes tea."), ("widget-user:8", "t1", "Omid likes coffee."),
         ("widget-user:7", "t2", "Sara, other account."))
    code, out, err = cli(db, client, "forget", "widget-user:7", "--tenant", "t1", "--json")
    assert (code, err) == (0, "")
    assert json.loads(out) == {"files": 1, "receipts": 1, "session_indexes": 1, "handoff_contacts": 0}   # And their hand-off contacts
    assert remembered(db, "widget-user:7") is None
    assert remembered(db, "widget-user:8") == "Omid likes coffee.", "another person's memory stays"
    assert remembered(db, "widget-user:7", "t2") == "Sara, other account.", "another account's stays"
    code, out, _ = cli(db, client, "forget", "widget-user:7", "--tenant", "t1")
    assert code == 0 and "nothing" in out.lower(), "a second run finds nothing and says so"


def test_forget_refuses_a_blank_subject_and_the_client_wide_tenant(db: BudgetDb, client: Path) -> None:
    seed(db, ("kept", "t1", "stays"))
    code, out, err = cli(db, client, "forget", "   ")
    assert code == 2 and out == "" and "needed" in err
    code, out, err = cli(db, client, "forget", "kept", "--tenant", "*")
    assert code == 2 and out == "" and "tenant" in err
    assert remembered(db, "kept") == "stays"


def test_forget_leaves_an_audit_record_of_who_for_whom_and_when_and_never_the_content(db: BudgetDb, client: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    """S4: an operator's erasure is recorded: who ran it, for which subject and tenant, when, how many rows. A structured
    line on the `agentogami.audit` logger (no erasure receipt or event fits: there is no run); never what was erased."""
    import getpass
    monkeypatch.setattr(getpass, "getuser", lambda: "ops-anna")
    seed(db, ("widget-user:7", "t1", "Sara secretly likes green tea."))
    with caplog.at_level("INFO", logger="agentogami.audit"):
        code, _, err = cli(db, client, "forget", "widget-user:7", "--tenant", "t1")
    assert code == 0
    [record] = [r for r in caplog.records if r.name == "agentogami.audit"]
    line = json.loads(record.getMessage().split(" ", 1)[1])
    assert line["event"] == "memory.forget" and line["operator"] == "ops-anna"
    assert (line["client_id"], line["tenant_id"], line["subject_id"]) == ("c1", "t1", "widget-user:7")
    assert line["counts"] == {"files": 1, "receipts": 1, "session_indexes": 1, "handoff_contacts": 0} and line["at"].endswith("+00:00")
    assert "green tea" not in record.getMessage() and "green tea" not in err


def leave(db: BudgetDb, subject: str, approval_id: str, **contact: str) -> None:
    """A hand-off contact as the visitor's own request stores it: through its one writer."""
    from datetime import datetime, timezone
    from agentogami.contracts import Scope
    from agentogami.hosts.handoff_contacts import ContactBody, put_contact

    async def go() -> None:
        engine = db.schema.engine()
        try:
            async with SqlUnitOfWorkFactory(engine)(Scope(client_id="c1", tenant_id="t1")) as uow:
                await put_contact(uow, client_id="c1", tenant_id="t1", approval_id=approval_id, run_id="run-" + approval_id,
                                  subject_id=subject, body=ContactBody(**contact), now=datetime.now(timezone.utc))
        finally:
            await engine.dispose()
    run_async(go())


def contacts(db: BudgetDb) -> list[tuple[str, str]]:
    async def go() -> list[tuple[str, str]]:
        engine = db.schema.engine()
        try:
            async with engine.connect() as connection:
                from sqlalchemy import text
                return [tuple(row) for row in (await connection.execute(text(
                    "SELECT subject_id, contact FROM handoff_contacts WHERE client_id = 'c1' ORDER BY contact")))]
        finally:
            await engine.dispose()
    return run_async(go())


def test_forget_erases_the_hand_off_contacts_of_a_visitor_by_subject_or_by_number_and_the_audit_counts_them(
        db: BudgetDb, client: Path, caplog: pytest.LogCaptureFixture) -> None:
    """An anonymous visitor's contact goes with `forget SUBJECT`, and one named by the phone number itself (written
    as a person would say it) goes with `forget NUMBER`; another visitor's stays. The audit line counts what went."""
    leave(db, "widget-visitor:aa11", "a" * 32, email="gone.by.subject@example.com")
    leave(db, "widget-visitor:bb22", "b" * 32, phone="+49 170 1234567")
    leave(db, "widget-visitor:cc33", "c" * 32, email="kept@example.com")
    with caplog.at_level("INFO", logger="agentogami.audit"):
        code, out, err = cli(db, client, "forget", "widget-visitor:aa11", "--tenant", "t1", "--json")
    assert (code, err) == (0, "") and json.loads(out)["handoff_contacts"] == 1
    [record] = [r for r in caplog.records if r.name == "agentogami.audit"]
    assert json.loads(record.getMessage().split(" ", 1)[1])["counts"]["handoff_contacts"] == 1
    assert "gone.by.subject" not in record.getMessage()
    code, out, _ = cli(db, client, "forget", "00491701234567", "--tenant", "t1", "--json")
    assert code == 0 and json.loads(out)["handoff_contacts"] == 1
    assert contacts(db) == [("widget-visitor:cc33", "kept@example.com")]


def test_forget_is_one_unit_so_a_failure_leaves_the_memory_and_the_contacts_as_they_were(
        db: BudgetDb, client: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The memory and the contacts are erased in one transaction: if the contacts part fails, the person's
    memory is not gone either (nothing half-done), and the operator runs it again."""
    from agentogami.hosts import handoff_contacts
    leave(db, "widget-user:9", "d" * 32, email="whole.or.nothing@example.com")
    seed(db, ("widget-user:9", "t1", "Remembered."))

    async def broken(*args, **kwargs):
        raise RuntimeError("the contacts part failed")
    monkeypatch.setattr(handoff_contacts, "forget_subject", broken)
    with pytest.raises(RuntimeError):
        cli(db, client, "forget", "widget-user:9", "--tenant", "t1")
    assert remembered(db, "widget-user:9") == "Remembered.", "the memory part rolled back with the failed contacts part"
    assert ("widget-user:9", "whole.or.nothing@example.com") in contacts(db)
