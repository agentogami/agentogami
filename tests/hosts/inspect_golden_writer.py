"""Writes the golden of `agentogami inspect RUN_ID --json` and builds the run the inspect tests read (work item 02.45;
runtime-hosts.md section 2 row 02.45, section 6 T02.45 `test_cli_inspect_json_golden`; design section 7.1 L585).

    python tests/hosts/inspect_golden_writer.py --write    # write golden/inspect_run.json
    python tests/hosts/inspect_golden_writer.py --check    # exit 1 on any drift, write nothing

It needs a Postgres test database: `AGENTOGAMI_TEST_DATABASE_URL`, as the Postgres tests (spec 00 section 4). The case:

1. A schema of its own on that database, migrated to head, and a run made through the real `Runtime` on the wiring
   of `tests/kernel/runtime/execute_harness.py:Rig`: started, claimed and executed to its end on a scripted model
   (the census transport: one text turn), with runtime's clock stopped at `runtime_harness.NOW`.
2. Fixed ids. The ids runtime, events and the gateway make with `uuid4` (the run and its segment, each event, each
   attempt) come from a counter, and the instant events stamp (`datetime.now` in `outbox`) is the clock's. Three
   values stay that runtime's clock and its ports do not reach, so the case writes them after the run, with one
   UPDATE each: `created_at` of the run and of its segment (the server's `now()`, `tables._created_at`) and the
   segment's `sdk_run_id` (the SDK's own uuid).
3. `agentogami inspect RUN_ID --tenant t1 --json` run in-process from a copy of `examples/assist_minimal`, on the
   schema, with the database URL pinned to the UTC time zone (a server's own zone would change the offset a
   timestamp prints with). The golden is the exact text it prints (``json.dumps(indent=2, sort_keys=True)`` and a
   final newline). It holds no path of the machine and no secret. A run that does not exit 0 is never written.

The golden holds the spec's hash and an attempt's token bound, which come from the example's `agent.yaml` and the
SDK's estimate; a change to either regenerates it (`--write`), and `--check` says so.

"""

from __future__ import annotations

import argparse
import contextlib
import io
import itertools
import os
import sys
import tempfile
import uuid
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest import mock

import check_golden_writer as check_writer
from sqlalchemy import text
from sqlalchemy.engine import URL, make_url

# The runtime tests' harness, from their folder, as `tests/kernel/compose/compose_harness.py` reaches the budget
# tests': pytest puts a test folder on `sys.path` only while it collects that folder.
_RUNTIME_TESTS = str(Path(__file__).resolve().parents[1] / "kernel" / "runtime")
if _RUNTIME_TESTS not in sys.path:
    sys.path.insert(0, _RUNTIME_TESTS)

import runtime_probe_tools  # noqa: E402,F401 - compose imports `tools.modules` by path; it must be in sys.modules
from execute_harness import Rig, Turn  # noqa: E402
from runtime_harness import NOW, RuntimeDb, migrated_runtime_db  # noqa: E402

from agentogami.hosts.cli import main  # noqa: E402
from agentogami.kernel.events import outbox  # noqa: E402
from agentogami.kernel.gateway import model as gateway_model  # noqa: E402
from agentogami.kernel.runtime import lifecycle  # noqa: E402
from agentogami.testing.db import PgSchema, read_test_database_url  # noqa: E402

GOLDEN = Path(__file__).resolve().parent / "golden" / "inspect_run.json"
REGENERATE = "python tests/hosts/inspect_golden_writer.py --write"

CLIENT_ID = "golden-client"
SESSION_ID = "golden-session"
INPUT = "hello"
ANSWER = "The answer is 42."
SDK_RUN_ID = "sdk-run-1"  # the segment's `sdk_run_id`, written after the run (the SDK makes a uuid for it)


class _CountingUuid4:
    """`uuid4` with a counter behind it: the same calls in the same order give the same ids. Each module that
    makes ids gets its own, so the order of one never moves another's."""

    def __init__(self) -> None:
        self._next = itertools.count(1)

    def __call__(self) -> uuid.UUID:
        return uuid.UUID(int=next(self._next))


class _StoppedAtNow(datetime):
    """`datetime` whose `now()` is runtime's stopped clock (`runtime_harness.NOW`): the instant `outbox` stamps."""

    @classmethod
    def now(cls, tz: Any = None) -> Any:
        return NOW.astimezone(tz)


@contextlib.contextmanager
def fixed_ids() -> Iterator[None]:
    """Every id runtime, events and the gateway make, the instant events stamp, and the gateway's own clock, fixed for the
    block. a settled attempt's `timing` is read on the gateway's progress clock (`gateway/model.py:_LoopClock`, the event
    loop's), which no runtime port reaches; stopped here, every time it records is 0 ms, so the golden is the same on every run.
    The stream's progress rule still waits on the loop's own timeout (`_LoopClock.within`), which this does not touch."""
    with contextlib.ExitStack() as stack:
        for module in (lifecycle, outbox, gateway_model):
            stack.enter_context(mock.patch.object(module, "uuid4", _CountingUuid4()))
        stack.enter_context(mock.patch.object(outbox, "datetime", _StoppedAtNow))
        stack.enter_context(mock.patch.object(gateway_model._LoopClock, "now", lambda self: 0.0))
        yield


@dataclass(frozen=True)
class Scenario:
    """What `scenario` made: its schema (`db`), the run's client, tenant, session and id."""

    db: RuntimeDb
    client_id: str
    tenant_id: str
    session_id: str
    run_id: str

    @property
    def url(self) -> str:
        """The schema's URL as the CLI reads it, with the session's time zone pinned to UTC (PgSchema's note: extend
        the URL's own `options`, never pass `options` in `connect_args`)."""
        url: URL = self.db.schema.url
        return url.update_query_dict({"options": f"{url.query['options']} -ctimezone=UTC"}).render_as_string(
            hide_password=False
        )


@contextlib.contextmanager
def scenario(base_url: str | URL) -> Iterator[Scenario]:
    """A migrated schema of its own on the test database `base_url`, and one completed run in it (see the module
    docstring). The schema is dropped when the block ends."""
    base = PgSchema(name="base", url=make_url(base_url))  # `migrated_runtime_db` takes the base's URL from it
    with contextlib.ExitStack() as stack:
        db = stack.enter_context(contextlib.contextmanager(migrated_runtime_db)(base))
        with fixed_ids():
            rig = Rig(db, [Turn(text=ANSWER)], client_id=CLIENT_ID, session_id=SESSION_ID)
            outcome = rig.execute(INPUT)
        if outcome.error is not None:
            raise outcome.error
        run_id = outcome.lease.run_id
        pinned = {"at": NOW, "run": run_id}
        db.execute(text("UPDATE runs SET created_at = :at WHERE run_id = :run"), pinned)
        db.execute(
            text("UPDATE run_segments SET created_at = :at, sdk_run_id = :sdk WHERE run_id = :run"),
            {**pinned, "sdk": SDK_RUN_ID},
        )
        yield Scenario(
            db=db, client_id=CLIENT_ID, tenant_id=rig.principal().tenant_id, session_id=SESSION_ID, run_id=run_id
        )


def cli_environ(made: Scenario, client_root: Path, **more: str) -> dict[str, str]:
    """The variables the CLI reads, on `made`'s database and for its client, with its files at `client_root`."""
    return {
        "AGENTOGAMI_DATABASE_URL": made.url, "AGENTOGAMI_CLIENT_ID": made.client_id,
        "AGENTOGAMI_CLIENT_ROOT": str(client_root), **more,
    }


@contextlib.contextmanager
def environment(environ: Mapping[str, str]) -> Iterator[None]:
    """`os.environ` as a fresh shell would hold it for the CLI: this process's, without any `AGENTOGAMI_` variable of
    its own (the test database's, say), plus `environ`. Put back when the block ends."""
    kept = {name: value for name, value in os.environ.items() if not name.startswith("AGENTOGAMI_")}
    with mock.patch.dict(os.environ, {**kept, **environ}, clear=True):
        yield


def run_cli(argv: Sequence[str], environ: Mapping[str, str]) -> tuple[int, str, str]:
    """`main(argv)` in-process under `environ` (see `environment`): its exit code, stdout and stderr."""
    stdout, stderr = io.StringIO(), io.StringIO()
    with environment(environ), contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = main(list(argv))
    return code, stdout.getvalue(), stderr.getvalue()


def render(base_url: str | URL) -> tuple[int, str]:
    """The exit code and the stdout of `inspect --json` on a fresh run (see the module docstring)."""
    with scenario(base_url) as made, tempfile.TemporaryDirectory(prefix="agentogami-inspect-golden-") as folder:
        client = check_writer.copy_example(Path(folder) / "client")
        code, out, _ = run_cli(
            ["inspect", made.run_id, "--env", "dev", "--tenant", made.tenant_id, "--json"], cli_environ(made, client)
        )
    return code, out


def _base_url(given: str | URL | None) -> str | URL:
    url = read_test_database_url() if given is None else given
    if url is None:
        raise SystemExit("AGENTOGAMI_TEST_DATABASE_URL is not set: the inspect golden needs the Postgres test database")
    return url


def check(base_url: str | URL | None = None) -> list[str]:
    """What differs between the golden and a fresh run (empty when it is current)."""
    code, out = render(_base_url(base_url))
    problems = [] if code == 0 else [f"inspect --json exited {code} on the run, not 0"]
    if not GOLDEN.is_file():
        return problems + [f"{GOLDEN.name}: missing"]
    if GOLDEN.read_text(encoding="utf-8") != out:
        problems.append(f"{GOLDEN.name}: differs from what inspect --json prints")
    return problems


def write(base_url: str | URL | None = None) -> None:
    code, out = render(_base_url(base_url))
    if code != 0:
        raise SystemExit(f"inspect --json exited {code} on the run: it is not written as a golden")
    GOLDEN.parent.mkdir(parents=True, exist_ok=True)
    GOLDEN.write_text(out, encoding="utf-8", newline="\n")


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write the inspect golden, or check that it is current.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="exit 1 if the golden is missing or changed; write nothing")
    mode.add_argument("--write", action="store_true", help="rewrite the golden from a fresh run")
    args = parser.parse_args(argv)
    if args.write:
        write()
        print(f"wrote {GOLDEN}")
        return 0
    problems = check()
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        print(f"the inspect golden is out of date: run `{REGENERATE}`", file=sys.stderr)
        return 1
    print("the inspect golden is current")
    return 0


if __name__ == "__main__":
    sys.exit(run())
