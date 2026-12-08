"""`agentogami holds`: the operator's list of holds of unknown usage, and their release (H1-07, (8); design section 9.3
L953: "Holds are released only with evidence: a usage report, or an operator decision recorded with its reason").

A stream that is cut, stalled or abandoned keeps its whole bound held on the day rows until the day ends, because nobody
reports what it cost; about sixteen of them stop a client's day. The owner's team runs, on the host
that reaches the database, as `reconcile` does:

    agentogami holds [--env ENV] [--tenant TENANT] [--json]                              # the holds a run that ended still keeps
    agentogami holds ATTEMPT_ID --reason "why it is safe to release" [--operator NAME] [--env ENV] [--tenant TENANT]

The first lists the held attempts of runs that are no longer live (a live run's hold is a request in flight). The second
releases one: `Budget.release_hold`, the budget component's, takes the hold off the day and run rows and queues the
`hold.released` event with the reason and the operator, in one unit. A release with no reason is refused before the
database is opened. It refuses too the hold of a run that is still live (its stream may still report its usage: release it
after the run ends) and an operator step's (a knowledge load's: it has no run to carry the event, and its tiny hold ends with
its UTC day), each in one line that says why.

The operator named in the record is `--operator`, the OS user by default. The command acts as the service `cli` of the
client's tenant (`--tenant`, the client's id by default) and finds the client, its deploy file and the database as `inspect`
and `reconcile` do; it builds no composer, model client or worker. The release is not a usage report: the attempt stays
unsettled and a later report still settles it.

The reason is on the run's `hold.released` event, and the events route (`GET /api/runs/{id}/events`) gives a run's events to
the client who owns it: write the reason for that reader (the contract has no operator-only place to keep it).
"""
from __future__ import annotations

import getpass
import json
import os
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import exc as sa_exc
from sqlalchemy import select

from agentogami.adapters.secrets import EnvSecretResolver
from agentogami.contracts import NotFound, Principal, PrincipalKind, ReservationPurpose, RunStatus
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import check_environment, load_client
from agentogami.hosts.inspect_run import SUBJECT_ID, InspectError
from agentogami.hosts.refusals import REFUSED, refusal_for
from agentogami.hosts.settings import ENV_VAR, HostSettings
from agentogami.hosts.wiring import DatabaseNotMigrated, schema_is_behind
from agentogami.kernel.budget import Budget
from agentogami.kernel.dispatch.resolution import MAX_QUEUE_PAGE
from agentogami.kernel.events.outbox import emit
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.tenancy import CLIENT_WIDE_TENANT
from agentogami.kernel.state import tables
from agentogami.kernel.state.event_loop import run_async
from agentogami.kernel.state.repositories import in_scope

__all__ = ["HoldRefused", "held_attempts", "release", "render"]

_LIVE = (RunStatus.ADMITTED, RunStatus.RUNNING, RunStatus.WAITING_APPROVAL)   # an attempt of these may still be in flight


class HoldRefused(InspectError):
    """The hold cannot be released by this command, and the line says why (a live run's, an operator step's)."""


def _os_user() -> str:
    try:
        return getpass.getuser().strip() or SUBJECT_ID
    except (KeyError, OSError):   # no passwd entry for the uid (a container): the service the command acts as
        return SUBJECT_ID


async def _never_fenced(uow: Any, fence: Any) -> Any:
    raise RuntimeError("a hold release fences no run")


def held_attempts(*, env: str = "dev", tenant: str | None = None, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
    """The attempts of the tenant that still hold money and whose run is no longer live, oldest first."""
    return _run(env, tenant, None, None, limit, offset)


def release(attempt_id: str, reason: str, *, env: str = "dev", tenant: str | None = None,
            operator: str | None = None) -> dict[str, Any]:
    """Release the hold of `attempt_id` with `reason`, recorded as released by `operator` (the OS user by default); the
    reservation as it is now. `ValueError` for a blank reason or operator (nothing is opened), `NotFound` for an attempt the
    tenant does not have, `HoldRefused` for a live run's hold and an operator step's."""
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("a release needs --reason: the decision is recorded with it")
    operator = _os_user() if operator is None else operator
    if not operator.strip():
        raise ValueError("--operator is blank: name who releases the hold")
    return _run(env, tenant, attempt_id, (reason, operator), 0, 0)


def _run(env: str, tenant: str | None, attempt_id: str | None, decision: tuple[str, str] | None, limit: int, offset: int) -> Any:
    environ = dict(os.environ)
    environ[ENV_VAR] = env   # `--env` is the environment: the variable's value, if any, is not read
    settings = None
    try:
        settings = HostSettings.from_env(environ)
        client = load_client(settings.client_root, settings.env)
        check_environment(client)
        tenant_id = tenant or settings.client_id
        if tenant_id == CLIENT_WIDE_TENANT:
            raise InspectError("name the holder's tenant; the client-wide tenant is reserved")
        actor = Principal(client_id=settings.client_id, tenant_id=tenant_id, subject_id=SUBJECT_ID,
                          kind=PrincipalKind.SERVICE, scopes=frozenset())

        async def go() -> Any:
            async with bootstrap(settings, secrets=EnvSecretResolver(environ),
                                 database_ref=client.deploy.state.postgres_dsn) as host:
                try:
                    async with host.units(scope_of(actor)) as uow:
                        if attempt_id is None:
                            return await _list(uow, limit, offset)
                        await _refuse_unless_releasable(uow, attempt_id)
                        reason, operator = decision
                        freed = await Budget(emit=emit, fence=_never_fenced).release_hold(
                            uow, attempt_id, reason=reason, operator=operator)
                        return freed.model_dump(mode="json")
                except sa_exc.ProgrammingError as error:
                    if not schema_is_behind(error):
                        raise
            raise DatabaseNotMigrated()

        return run_async(go())
    except REFUSED as error:
        raise InspectError(refusal_for(error, settings).why) from None


async def _refuse_unless_releasable(uow: Any, attempt_id: str) -> None:
    """`NotFound` for an attempt the tenant does not have; `HoldRefused` when its run is still live or it has no run."""
    held, runs = tables.reservations, tables.runs
    row = (await uow.session.execute(
        select(held.c.run_id, runs.c.status.label("run_status")).select_from(held.outerjoin(runs, runs.c.run_id == held.c.run_id))
        .where(held.c.attempt_id == attempt_id, *in_scope(held, uow.scope))
    )).mappings().first()
    if row is None:
        raise NotFound(f"no attempt {attempt_id!r}")
    if row["run_status"] is None:
        raise HoldRefused(f"attempt {attempt_id} is an operator step's (a knowledge load's), not a run's: an operator-step hold "
                          "ends with the UTC day and is not released here")
    if row["run_status"] in [status.value for status in _LIVE]:
        raise HoldRefused(f"attempt {attempt_id} belongs to a run that is still {row['run_status']}: its stream may still "
                          "report its usage; release the hold after the run ends")


async def _list(uow: Any, limit: int, offset: int) -> list[dict[str, Any]]:
    if not 1 <= limit <= MAX_QUEUE_PAGE or offset < 0:
        raise ValueError("invalid page")
    held, runs = tables.reservations, tables.runs
    rows = (await uow.session.execute(
        select(held.c.attempt_id, held.c.run_id, held.c.held, held.c.currency, held.c.role, held.c.model, held.c.created_at,
               runs.c.status.label("run_status"))
        .join(runs, runs.c.run_id == held.c.run_id)
        .where(*in_scope(held, uow.scope), held.c.status == "held", held.c.held > 0,
               held.c.purpose != ReservationPurpose.CHILD.value, runs.c.status.notin_([s.value for s in _LIVE]))
        .order_by(held.c.created_at, held.c.attempt_id).limit(limit).offset(offset)
    )).mappings()
    return [{**row, "created_at": row["created_at"].isoformat()} for row in rows]


def render(value: Mapping[str, Any] | Sequence[Mapping[str, Any]], *, as_json: bool) -> str:
    if as_json:
        return json.dumps(value, sort_keys=True, indent=2)
    if isinstance(value, Mapping):   # a release
        return f"released {value['attempt_id']}: no longer holds money (usage still unknown)"
    return "\n".join(f"{row['attempt_id']}  {row['run_id']}  {row['run_status']}  {row['held']} {row['currency']} micro  "
                     f"{row['model'] or '-'}  {row['created_at']}" for row in value) or "No holds of unknown usage."
