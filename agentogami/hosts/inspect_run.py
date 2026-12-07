"""`agentogami inspect`: one run, shown to the operator who can reach the database (work item 02.45; runtime-hosts.md
section 2 row 02.45, section 4 "Process model"; design section 7.1 L585, section 12.3 L1267).

`inspect_run(run_id, env=..., tenant=...)` finds the client, its deploy file and the database as
`python -m agentogami.hosts` does, with the host's own functions and in its order, and nothing else:

1. `HostSettings.from_env`: the client's id (`AGENTOGAMI_CLIENT_ID`), its root (`AGENTOGAMI_CLIENT_ROOT`, the working folder
   by default) and the database, with `--env` as the environment (`AGENTOGAMI_ENV` is not read: the flag has a default);
2. `load_client` and `check_environment`: `agent.yaml` and `deploy/<env>.yaml`. The client's own code is not imported
   (`validate` and `put_client_on_path` are the host's, before a run is composed; there is no composition here);
3. `bootstrap`, with `EnvSecretResolver` and the deploy file's `state.postgres_dsn`: the URL is the variable, else the
   secret variable's reference, else the deploy file's (`resolve_database_url`), and the engine is checked with a
   `SELECT 1` before it is used.

Then one read, `kernel.runtime.inspection.read_inspection`, the function `Runtime.inspect` is, with a SERVICE principal
`cli` of the client and tenant (`--tenant`, the client's id by default) holding `OPERATOR_SCOPE`; the tenant `*`, the
reserved tenant of the client-wide rows that no principal holds (`policy.scope_of`), is refused first. Read-only by
construction: it builds no composer, model client, relay, worker or scanner, registers no host, takes no lease and
holds no secret but the database's; the one unit it reads in issues SELECTs only (the unit commits an empty
transaction). A run that is not there, one of another tenant and one of another client are the same `NotFound`
, which the command prints as one line.

The command is a sync function, as `check` is: it drives the async API with `run_async` (no bridge, no second
loop; the Selector loop on Windows), and the engine `bootstrap` builds is disposed when the block ends.

`render_inspection_json` and `render_inspection_text` print the record. The text view is Hermes's `show`, adapted: a
header, one line per segment, the usage in one line, one line per event (seq, type, time); a payload is in the JSON,
never in the text. Every time is UTC with milliseconds, so the text does not depend on the machine's zone.

Pattern from hermes-agent@0a374d167 hermes_cli/kanban.py:_cmd_show (L473-600: a `--json` flag that prints the object
whole, and a text view with a `field()` line for each header value, a section for each list and a line for each
event or run) and hermes_cli/kanban_output.py:_err (L56-58), with changes: Hermes reads one SQLite file with no actor;
here the actor is a principal of a client and tenant, the read is the runtime's own, and the events are shown by
seq and type only.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from datetime import datetime, timezone

from sqlalchemy import exc as sa_exc

from agentogami.adapters.secrets import EnvSecretResolver
from agentogami.contracts import Principal, PrincipalKind, SecretRef, SecretResolver
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import check_environment, load_client
from agentogami.hosts.refusals import REFUSED, refusal_for
from agentogami.hosts.settings import CLIENT_ID_VAR, ENV_VAR, HostSettings
from agentogami.hosts.wiring import DatabaseNotMigrated, schema_is_behind
from agentogami.kernel.policy.tenancy import CLIENT_WIDE_TENANT
from agentogami.kernel.runtime.inspection import OPERATOR_SCOPE, RunInspection, read_inspection
from agentogami.kernel.state.event_loop import run_async

__all__ = ["InspectError", "inspect_run", "render_inspection_json", "render_inspection_text"]

SUBJECT_ID = "cli"  # the subject of the principal the command acts as


class InspectError(Exception):
    """The command could not run: `message` is one line that names what to fix (the host's own words, `refusals.py`) and
    holds no value."""

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


def inspect_run(
    run_id: str, *, env: str = "dev", tenant: str | None = None, environ: Mapping[str, str] | None = None
) -> RunInspection:
    """The run `run_id` of the client in the environment's variables (`os.environ` by default), read in `tenant` (the
    client's id by default). Raises `NotFound` when there is no such run for the operator, and `InspectError`
    when the command cannot run (see the module docstring)."""
    environ = dict(os.environ if environ is None else environ)
    environ[ENV_VAR] = env  # `--env` is the environment: the variable's value, if any, is not read
    settings: HostSettings | None = None
    try:
        settings = HostSettings.from_env(environ)
        client = load_client(settings.client_root, settings.env)
        check_environment(client)
        tenant_id = tenant or settings.client_id
        if tenant_id == CLIENT_WIDE_TENANT:  # no principal holds it (`scope_of` refuses it): one line, not a traceback
            given = "--tenant" if tenant else f"{CLIENT_ID_VAR}, the default of --tenant,"
            raise InspectError(
                f"{given} cannot be {CLIENT_WIDE_TENANT!r}, the reserved tenant of the client-wide rows: name the "
                "run's tenant"
            )
        actor = Principal(
            client_id=settings.client_id, tenant_id=tenant_id, subject_id=SUBJECT_ID,
            kind=PrincipalKind.SERVICE, scopes=frozenset({OPERATOR_SCOPE}),
        )
        return run_async(_read(settings, EnvSecretResolver(environ), client.deploy.state.postgres_dsn, actor, run_id))
    except REFUSED as error:
        raise InspectError(refusal_for(error, settings).why) from None


async def _read(
    settings: HostSettings, secrets: SecretResolver, database_ref: SecretRef | None, actor: Principal, run_id: str
) -> RunInspection:
    """`read_inspection` on the units `bootstrap` builds, and nothing else of the host."""
    async with bootstrap(settings, secrets=secrets, database_ref=database_ref) as host:
        try:
            return await read_inspection(host.units, actor, run_id)
        except sa_exc.ProgrammingError as error:
            if not schema_is_behind(error):
                raise
        # Raised outside the `except`, so the driver's error, which names the tables, is not chained to it.
        raise DatabaseNotMigrated()


def render_inspection_json(inspection: RunInspection) -> str:
    """The record as JSON: pydantic's own dump of it, with a stable key order (sorted), ASCII only so any console prints
    it, and nothing added."""
    return json.dumps(inspection.model_dump(mode="json"), indent=2, sort_keys=True)


def render_inspection_text(inspection: RunInspection) -> str:
    """The run as Hermes's `show` prints a task: a header line and its fields, the segments, the usage and the events,
    one line each. Only what the store holds: no payload, no input, no output."""
    run = inspection.run
    header = [
        ("stop reason", _text(run.stop_reason)),
        ("resume compatibility", inspection.resume_compatibility),
        *([("limit reason", run.limit_reason.value)] if run.limit_reason is not None else []),
        ("session", run.session_id),
        ("generation", str(run.generation)),
        ("created", _utc(run.created_at)),
        ("deadline", _utc(run.deadline)),
        ("active time", f"{run.active_time_s:.1f}s"),
    ]
    width = max(len(label) for label, _ in header) + 2
    lines = [f"Run {run.run_id}: {run.status.value}"]
    lines += [f"  {label + ':':<{width}}{value}" for label, value in header]
    lines += ["", f"Segments ({len(inspection.segments)}):"]
    for segment in inspection.segments:
        ended = "open" if segment.ended_at is None else f"ended {_utc(segment.ended_at)} {_text(segment.end_reason)}"
        lines.append(
            f"  {segment.segment_id}  generation {segment.generation}  worker {segment.worker}  "
            f"started {_utc(segment.started_at)}  {ended}"
        )
    usage = inspection.usage
    lines += [
        "",
        f"Usage (micro-units): settled {usage.settled.amount} {usage.settled.currency}, "
        f"held {usage.held.amount} {usage.held.currency}",
        "",
        f"Events ({len(inspection.events)}):",
    ]
    type_width = max((len(event.type.value) for event in inspection.events), default=0)
    lines += [f"  {event.seq:<4}{event.type.value:<{type_width}}  {_utc(event.ts)}" for event in inspection.events]
    lines += ["", f"Operations ({len(inspection.operations)}):"]
    lines += [f"  {op.op_id}  {op.tool}  {op.status.value}" for op in inspection.operations]
    lines += ["", f"Attempts ({len(inspection.attempts)}):"]
    lines += [f"  {event.attempt_id}  {event.op_id}  {_utc(event.ts)}" for event in inspection.attempts]
    lines += ["", f"Approvals ({len(inspection.approvals)}):"]
    lines += [f"  {approval.approval_id}  {approval.status.value}" for approval in inspection.approvals]
    return "\n".join(lines)


def _text(value: object) -> str:
    """A value that may be unset, as the text view shows it: its text, or ``-``."""
    if value is None:
        return "-"
    return str(getattr(value, "value", value))


def _utc(moment: datetime) -> str:
    """`moment` in UTC with milliseconds, ``2026-10-12T09:00:00.000Z``."""
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

