"""T02.45, `agentogami inspect RUN_ID [--env ENV] [--tenant TENANT] [--json]` (work item 02.45; runtime-hosts.md section 2
row 02.45, section 6 T02.45; design section 7.1 L585, section 12.3 L1267).

The command shows one run to the operator who can reach the database: the `runs` row, its segments, its usage (settled
and held) and its events. It is read-only: it opens the database and reads, with no composer, model client, relay,
worker or scanner, and it holds no secret but the database's. The client, its deploy file and the database URL are
found as `python -m agentogami.hosts` finds them (the settings from the environment, the client's files, then the URL
from the variable, the secret variable or the deploy file's `state.postgres_dsn`). The actor is a SERVICE principal
`cli` of the client and tenant (`--tenant`, the client's id by default) with the operator scope, so a run of another
tenant or client is not there for it (R3), and the answer for a run that is not there, one of another tenant and one of
another client is the same line, exit 1.

The run is made once for the module, through the real `Runtime` on a scripted model with fixed ids and a stopped clock
(`inspect_golden_writer.scenario`), on the Postgres test database. The golden is kept by `inspect_golden_writer.py`
(`--write`, `--check`).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import inspect_golden_writer as writer
import pytest
from check_golden_writer import copy_example
from runtime_harness import Ports, make_runtime, new_id, principal
from sqlalchemy import text
from wiring_harness import DSN_VARIABLE, KEY_VARIABLE, database_url

from agentogami.adapters.secrets import variable_for
from agentogami.contracts import SecretRef
from agentogami.hosts import bootstrap as bootstrap_module
from agentogami.hosts.cli import main
from agentogami.kernel.state import tables
from agentogami.testing.db import PgSchema, isolated_schema

postgres = pytest.mark.postgres  # the tests that need the Postgres test database

NEVER_PRINTED = "postgresql+psycopg://agentogami:never-printed@127.0.0.1:1/agentogami"
EVENT_TYPES = [
    "run.admitted", "run.claimed", "segment.started", "attempt.admitted", "attempt.settled", "segment.ended",
    "run.completed",
]


@pytest.fixture(scope="module")
def made(pg_schema: PgSchema) -> Iterator[writer.Scenario]:
    """A schema of its own for this module, migrated, with one completed run in it (the golden's)."""
    with writer.scenario(pg_schema.url) as scenario:
        yield scenario


@pytest.fixture
def client(tmp_path: Path) -> Path:
    """A copy of the assist example: the client's folder."""
    return copy_example(tmp_path / "client")


def inspect(
    made: writer.Scenario, client: Path, *args: str, run_id: str | None = None, **environ: str
) -> tuple[int, str, str]:
    """`agentogami inspect <run> *args` on the module's database, for the module's client unless `environ` says
    otherwise: the exit code, stdout and stderr."""
    argv = ["inspect", made.run_id if run_id is None else run_id, *args]
    return writer.run_cli(argv, writer.cli_environ(made, client, **environ))


# --------------------------------------------------------------------------------------------
# What it prints
# --------------------------------------------------------------------------------------------


@postgres
def test_cli_inspect_json_golden(made: writer.Scenario, client: Path, pg_schema: PgSchema) -> None:
    """The run's `RunInspection` as JSON (pydantic's dump, sorted keys, nothing added) is byte-for-byte the golden, from
    a run made afresh through the real runtime: so the golden is stable and the command prints the record whole. The
    command needs no model key (none is in the environment)."""
    environ = writer.cli_environ(made, client)
    assert KEY_VARIABLE not in environ

    code, out, err = writer.run_cli(["inspect", made.run_id, "--tenant", made.tenant_id, "--json"], environ)

    assert code == 0
    assert err == ""
    assert out == writer.GOLDEN.read_text(encoding="utf-8"), f"run `{writer.REGENERATE}`"
    shown = json.loads(out)
    assert list(shown) == ["approvals", "attempts", "events", "operations", "resume_compatibility", "run", "segments", "usage"]
    assert shown["resume_compatibility"] == "Compatible contract origin and readable message history."
    assert shown["run"]["run_id"] == made.run_id
    assert [event["seq"] for event in shown["events"]] == list(range(1, 8))
    assert shown["usage"] == {"held": {"amount": 0, "currency": "USD"}, "settled": {"amount": 80, "currency": "USD"}}
    assert writer.check(pg_schema.url) == [], f"run `{writer.REGENERATE}`"


@postgres
def test_cli_inspect_text_shows_the_run_segments_usage_and_events(
    made: writer.Scenario, client: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Hermes's `show` adapted: a header (id, status, stop reason, generation, times), one line per segment, one usage
    line (settled and held) and one line per event (seq, type, time), from the client's own folder (no
    `AGENTOGAMI_CLIENT_ROOT`). The payloads are the JSON's: neither the run's answer nor an event's fields are here."""
    monkeypatch.chdir(client)
    environ = writer.cli_environ(made, client)
    del environ["AGENTOGAMI_CLIENT_ROOT"]

    code, out, err = writer.run_cli(["inspect", made.run_id, "--tenant", made.tenant_id], environ)

    assert code == 0
    assert err == ""
    lines = out.splitlines()
    assert lines[0] == f"Run {made.run_id}: completed"
    header = {line.split(":")[0].strip(): line.split(":", 1)[1].strip() for line in lines[1 : lines.index("")]}
    assert list(header) == ["stop reason", "resume compatibility", "session", "generation", "created", "deadline", "active time"]
    assert header["stop reason"] == "-"
    assert header["resume compatibility"] == "Compatible contract origin and readable message history."
    assert header["session"] == made.session_id
    assert header["generation"] == "1"
    assert header["created"] == "2026-10-12T09:00:00.000Z"
    assert header["deadline"] == "2026-10-12T10:00:00.000Z"
    assert header["active time"] == "0.0s"
    [segment_line] = [line for line in lines if line.startswith("  seg_")]
    at = "2026-10-12T09:00:00.000Z"
    for part in ("generation 1", "worker worker-a", f"started {at}", f"ended {at}", "completed"):
        assert part in segment_line
    assert lines[lines.index("Segments (1):") + 1] == segment_line
    assert "Usage (micro-units): settled 80 USD, held 0 USD" in lines
    event_lines = lines[lines.index("Events (7):") + 1 : lines.index("Operations (0):") - 1]
    assert "Attempts (0):" in lines and "Approvals (0):" in lines
    assert [line.split()[1] for line in event_lines] == EVENT_TYPES
    assert [line.split()[0] for line in event_lines] == [str(seq) for seq in range(1, 8)]
    assert all(line.endswith("2026-10-12T09:00:00.000Z") for line in event_lines)
    assert writer.ANSWER not in out
    assert "spec_hash" not in out and "payload" not in out and "bound" not in out


@postgres
@pytest.mark.parametrize("source", ["url-variable", "secret-variable", "deploy-file"])
def test_inspect_finds_the_database_as_the_host_does(made: writer.Scenario, client: Path, source: str) -> None:
    """The URL is read in the host's order: `AGENTOGAMI_DATABASE_URL`, else the secret `AGENTOGAMI_DATABASE_URL_SECRET`
    names, else the deploy file's `state.postgres_dsn` (a secret, here the example's own). Each finds the same run."""
    environ = writer.cli_environ(made, client)
    url = environ.pop("AGENTOGAMI_DATABASE_URL")
    if source == "url-variable":
        environ["AGENTOGAMI_DATABASE_URL"] = url
    elif source == "secret-variable":
        environ["AGENTOGAMI_DATABASE_URL_SECRET"] = "primary-database"
        environ[variable_for(SecretRef(secret="primary-database"))] = url
    else:
        environ[DSN_VARIABLE] = url

    code, out, err = writer.run_cli(["inspect", made.run_id, "--tenant", made.tenant_id], environ)

    assert (code, err) == (0, "")
    assert out.startswith(f"Run {made.run_id}: completed")
    assert url not in out


@postgres
def test_inspect_tenant_defaults_to_the_clients_id(made: writer.Scenario, client: Path) -> None:
    """`tenant_id` equals `client_id` when the client has no sub-tenants (`Principal`): with no `--tenant`, the run of
    the client's own tenant is shown, and the golden's run of tenant `t1` is not there."""
    own = new_id("client")
    started = made.db.run(
        lambda engine: make_runtime(engine, Ports(), client_id=own).start(
            principal(client_id=own, tenant_id=own), new_id("session"), "hello", new_id("key")
        )
    )

    shown = inspect(made, client, run_id=started, AGENTOGAMI_CLIENT_ID=own)
    other = inspect(made, client)  # the golden's client, no tenant given: its run is tenant t1's

    assert shown[0] == 0 and shown[1].startswith(f"Run {started}: admitted"), shown
    assert other[0] == 1 and other[2] == f"agentogami inspect: no run {made.run_id}\n"


# --------------------------------------------------------------------------------------------
# Not found and read-only
# --------------------------------------------------------------------------------------------


@postgres
def test_inspect_not_found_is_one_line_for_a_missing_run_another_tenants_and_another_clients(
    made: writer.Scenario, client: Path
) -> None:
    """A run that is not there, a run of another tenant and a run of another client all give `no run RUN_ID`, one
    line on stderr, exit 1, and nothing on stdout, in text and in JSON: never a hint that the run exists. The line
    quotes only the id the operator typed."""
    cases = [
        ("missing", "run-that-is-not-there", [], {}),
        ("another tenant", made.run_id, ["--tenant", "another-tenant"], {}),
        ("another client", made.run_id, ["--tenant", made.tenant_id], {"AGENTOGAMI_CLIENT_ID": "another-client"}),
        ("the client's own tenant", made.run_id, [], {}),  # the run is tenant t1's, the default is the client's id
    ]
    for name, run_id, flags, environ in cases:
        for shape in ([], ["--json"]):
            code, out, err = inspect(made, client, *flags, *shape, run_id=run_id, **environ)
            assert (code, out, err) == (1, "", f"agentogami inspect: no run {run_id}\n"), (name, shape)
    present = inspect(made, client, "--tenant", made.tenant_id)
    assert present[0] == 0


@postgres
def test_inspect_reads_and_writes_nothing(made: writer.Scenario, client: Path) -> None:
    """The command is read-only: every table of the schema (every run, segment, event, budget and request row, the
    outbox's `exported_at` included) holds the same rows after it, whether it showed the run, showed it as JSON or
    found nothing. No relay runs, so no event is exported."""
    before = made.db.snapshot()
    assert len(before["outbox_events"]) >= 7  # the golden run's events, and the other tests' runs'
    assert before["runs"] and before["budget_scopes"]

    for args, run_id in (([], None), (["--json"], None), ([], "no-such-run")):
        inspect(made, client, "--tenant", made.tenant_id, *args, run_id=run_id)

    assert made.db.snapshot() == before
    exported = made.db.execute(text("SELECT count(*) FROM outbox_events WHERE exported_at IS NOT NULL"))
    assert exported[0][0] == 0
    assert tables.outbox_events.c.exported_at is not None  # the column the count reads exists


# --------------------------------------------------------------------------------------------
# Could not run (exit 2): one line, naming the source, never a value
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("source", "named", "not_named"),
    [
        ("url-variable", "the URL from AGENTOGAMI_DATABASE_URL", ["AGENTOGAMI_DATABASE_URL_SECRET", "postgres_dsn"]),
        ("secret-variable", "the URL from AGENTOGAMI_DATABASE_URL_SECRET", ["postgres_dsn"]),
        ("deploy-file", "the URL from the deploy file's state.postgres_dsn", ["AGENTOGAMI_DATABASE_URL"]),
    ],
)
def test_inspect_database_down_is_one_line_naming_the_source(
    source: str, named: str, not_named: list[str], client: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The database does not answer (port 1): exit 2, one line on stderr, with no traceback, naming where the URL was
    read from (the URL variable, the secret variable or the deploy file's `state.postgres_dsn`), never the URL or its
    password, and nothing on stdout."""
    monkeypatch.setattr(bootstrap_module, "DATABASE_CONNECT_TIMEOUT_S", 1.0)
    environ = {"AGENTOGAMI_CLIENT_ID": "c1", "AGENTOGAMI_CLIENT_ROOT": str(client)}
    if source == "url-variable":
        environ["AGENTOGAMI_DATABASE_URL"] = NEVER_PRINTED
    elif source == "secret-variable":
        environ["AGENTOGAMI_DATABASE_URL_SECRET"] = "primary-database"
        environ[variable_for(SecretRef(secret="primary-database"))] = NEVER_PRINTED
    else:
        environ[DSN_VARIABLE] = NEVER_PRINTED

    code, out, err = writer.run_cli(["inspect", "run-1"], environ)

    assert code == 2
    assert out == ""
    assert len(err.strip().splitlines()) == 1, err
    assert err.startswith("agentogami inspect: the database did not answer")
    assert named in err
    for other in not_named:
        assert other not in err
    assert "never-printed" not in err and NEVER_PRINTED not in err and "Traceback" not in err


@postgres
def test_inspect_schema_not_migrated_is_one_line_exit_2(pg_schema: PgSchema, client: Path) -> None:
    """A database that answers but holds no tables: exit 2, one line that says it is not migrated and what to run, as
    the host says it (`DatabaseNotMigrated`), and nothing of the database."""
    with isolated_schema(pg_schema.url) as empty:
        environ = {
            "AGENTOGAMI_DATABASE_URL": database_url(empty), "AGENTOGAMI_CLIENT_ID": "c1",
            "AGENTOGAMI_CLIENT_ROOT": str(client),
        }
        code, out, err = writer.run_cli(["inspect", "run-1"], environ)

    assert code == 2
    assert out == ""
    assert len(err.strip().splitlines()) == 1, err
    assert err.startswith("agentogami inspect: the database is not migrated")
    assert "alembic upgrade head" in err
    assert "Traceback" not in err and "UndefinedTable" not in err


@pytest.mark.parametrize(
    ("case", "named"),
    [
        ("no-client-id", ["AGENTOGAMI_CLIENT_ID"]),
        ("two-urls", ["AGENTOGAMI_DATABASE_URL", "AGENTOGAMI_DATABASE_URL_SECRET", "at most one"]),
        ("not-a-postgres-url", ["AGENTOGAMI_DATABASE_URL", "is refused"]),
        ("no-agent-yaml", ["agent.yaml", "AGENTOGAMI_CLIENT_ROOT"]),
        ("no-deploy-file", ["deploy/prod.yaml", "AGENTOGAMI_CLIENT_ROOT"]),
        ("spec-refused", ["the spec is refused", "agentogami check"]),
    ],
)
def test_inspect_cannot_run_is_one_line_exit_2(case: str, named: list[str], client: Path) -> None:
    """Each thing the command needs and does not have is exit 2 and one line that names it (the variable or the file),
    in the host's own words: nothing on stdout, no value, no traceback. The database is never tried (its URL is
    port 1 here, and a try would take the connect timeout, not fail at once)."""
    environ = {"AGENTOGAMI_DATABASE_URL": NEVER_PRINTED, "AGENTOGAMI_CLIENT_ID": "c1", "AGENTOGAMI_CLIENT_ROOT": str(client)}
    argv = ["inspect", "run-1"]
    if case == "no-client-id":
        del environ["AGENTOGAMI_CLIENT_ID"]
    elif case == "two-urls":
        environ["AGENTOGAMI_DATABASE_URL_SECRET"] = "primary-database"
    elif case == "not-a-postgres-url":
        environ["AGENTOGAMI_DATABASE_URL"] = "sqlite://agentogami:never-printed@localhost/agentogami.db"
    elif case == "no-agent-yaml":
        (client / "agent.yaml").unlink()
    elif case == "no-deploy-file":
        argv += ["--env", "prod"]
    elif case == "spec-refused":
        (client / "agent.yaml").write_text("spec_version: 1\nname: broken\nunknown_field: 1\n", encoding="utf-8")

    code, out, err = writer.run_cli(argv, environ)

    assert code == 2, err
    assert out == ""
    assert len(err.strip().splitlines()) == 1, err
    assert err.startswith("agentogami inspect: ")
    for name in named:
        assert name in err, err
    assert "never-printed" not in err and "Traceback" not in err


def test_inspect_reserved_tenant_is_one_line_exit_2(client: Path) -> None:
    """`--tenant '*'` names the reserved tenant of the client-wide rows, which no principal may hold (`scope_of`
    refuses it): exit 2 and one line naming `--tenant`, before the principal is built and before any database is
    tried (its URL is port 1 here), never a traceback."""
    environ = {"AGENTOGAMI_DATABASE_URL": NEVER_PRINTED, "AGENTOGAMI_CLIENT_ID": "c1", "AGENTOGAMI_CLIENT_ROOT": str(client)}

    code, out, err = writer.run_cli(["inspect", "run-1", "--tenant", "*"], environ)

    assert (code, out) == (2, ""), err
    assert len(err.strip().splitlines()) == 1, err
    assert err.startswith("agentogami inspect: ") and "--tenant" in err, err
    assert "never-printed" not in err and "Traceback" not in err


def test_inspect_secret_unset_is_named_by_its_variable(client: Path) -> None:
    """With no URL variable, the database is the deploy file's `state.postgres_dsn`, a secret reference: unset, the line
    names the secret and the variable that holds it (the host's own line for it), and no database is tried."""
    environ = {"AGENTOGAMI_CLIENT_ID": "c1", "AGENTOGAMI_CLIENT_ROOT": str(client)}

    code, out, err = writer.run_cli(["inspect", "run-1"], environ)

    assert (code, out) == (2, "")
    assert err.startswith("agentogami inspect: ")
    assert "assist-minimal/dev/postgres-dsn" in err and DSN_VARIABLE in err
    assert len(err.strip().splitlines()) == 1, err


@pytest.mark.parametrize(
    "argv",
    [["inspect"], ["inspect", "run-1", "--env", "../prod"], ["inspect", "run-1", "--tenant", "  "], ["inspect", "  "]],
    ids=["no-run-id", "env-climbs-out", "blank-tenant", "blank-run-id"],
)
def test_inspect_usage_errors_are_exit_2(argv: list[str], client: Path) -> None:
    """A usage error is exit 2 before anything is read: no run id, an environment name that is a path, a blank tenant
    or run id."""
    code, out, _ = writer.run_cli(argv, {"AGENTOGAMI_CLIENT_ID": "c1", "AGENTOGAMI_CLIENT_ROOT": str(client)})

    assert (code, out) == (2, "")


def test_agentogami_help_lists_inspect(capsys: pytest.CaptureFixture[str]) -> None:
    """`agentogami --help` lists `inspect`, and `agentogami inspect --help` names its arguments."""
    assert main(["--help"]) == 0
    listed = capsys.readouterr().out
    assert "inspect" in listed

    assert main(["inspect", "--help"]) == 0
    usage = capsys.readouterr().out
    for argument in ("RUN_ID", "--env", "--tenant", "--json"):
        assert argument in usage
