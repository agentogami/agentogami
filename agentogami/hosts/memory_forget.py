"""`agentogami memory forget SUBJECT`: the operator's erasure of one person's memory (`PgMemoryStore.forget_person`).

A client's operator runs it on the host that reaches the agent's database, as `holds` and `reconcile` do:

    agentogami memory forget SUBJECT [--env ENV] [--tenant TENANT] [--json]

It deletes that person's profile, its publication receipts and their stored conversation snapshots, for every agent of the
tenant, in one transaction, and then the contacts they left for a hand-off (by SUBJECT, or by the email address or
phone number itself, since an anonymous visitor is known to the client by what they typed). The agent-wide notes, every other person and every other tenant are untouched. SUBJECT is the id
the agent knows the person by (a signed-in visitor is `widget-user:<id>`; staff, their token's user). It finds the client,
its deploy file and the database as `inspect` does and builds no composer or model client. A person who asks the agent to
forget needs no operator (the agent edits their own profile); this command is for a request made to the client, outside the chat.
What it does not reach: copies in run messages and in operation records (`previous_content`, `result_content`).
Every run of this command leaves an audit record (who, which subject, which tenant, when, row counts; never content): one
structured line on the `agentogami.audit` logger, at WARNING so an operator's terminal and the container log both show it.
"""
# DECISION-NEEDED: should erasing a person's memory also scrub their text from run messages and operation preconditions
# (kernel retention, design 8.1 / erasure), which this command and the agent's own forget cannot reach? - see 
from __future__ import annotations

import getpass
import json
import logging
import os
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import exc as sa_exc

from agentogami.adapters.secrets import EnvSecretResolver
from agentogami.capabilities.memory.pg_store import PgMemoryStore
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import check_environment, load_client
from agentogami.hosts.inspect_run import InspectError
from agentogami.hosts.refusals import REFUSED, refusal_for
from agentogami.hosts.settings import ENV_VAR, HostSettings
from agentogami.hosts.wiring import DatabaseNotMigrated, schema_is_behind
from agentogami.kernel.policy.tenancy import CLIENT_WIDE_TENANT
from agentogami.kernel.state.event_loop import run_async

__all__ = ["forget_person", "render"]

audit = logging.getLogger("agentogami.audit")


def forget_person(subject: str, *, env: str = "dev", tenant: str | None = None) -> dict[str, int]:
    """Row counts erased for `subject` in `tenant` (the client's id by default). `InspectError` for a refusal the operator can act on."""
    if not isinstance(subject, str) or not subject.strip():
        raise InspectError("name the person to forget")
    environ = dict(os.environ)
    environ[ENV_VAR] = env
    settings = None
    try:
        settings = HostSettings.from_env(environ)
        client = load_client(settings.client_root, settings.env)
        check_environment(client)
        tenant_id = tenant or settings.client_id
        if tenant_id == CLIENT_WIDE_TENANT:
            raise InspectError("name the person's tenant; the client-wide tenant is reserved")

        async def go() -> dict[str, int]:
            async with bootstrap(settings, secrets=EnvSecretResolver(environ),
                                 database_ref=client.deploy.state.postgres_dsn) as host:
                try:
                    # The person's memory and the contacts they left for a hand-off (by their subject, or the
                    # address or number itself) go in ONE transaction: a failure in either leaves both as they were.
                    from contextlib import asynccontextmanager
                    from agentogami.contracts import Scope
                    from agentogami.hosts.handoff_contacts import forget_subject
                    async with host.units(Scope(client_id=settings.client_id, tenant_id=tenant_id)) as uow:
                        @asynccontextmanager
                        async def same_unit(_scope):
                            yield uow
                        counts = await PgMemoryStore(same_unit).forget_person(settings.client_id, tenant_id, subject.strip())
                        counts["handoff_contacts"] = await forget_subject(uow.session, settings.client_id, tenant_id,
                                                                          subject.strip())
                    return counts
                except sa_exc.ProgrammingError as error:
                    if not schema_is_behind(error):
                        raise
            raise DatabaseNotMigrated()

        counts = run_async(go())
    except REFUSED as error:
        raise InspectError(refusal_for(error, settings).why) from None
    audit.warning("audit %s", json.dumps({
        "event": "memory.forget", "operator": _operator(), "client_id": settings.client_id, "tenant_id": tenant_id,
        "subject_id": subject.strip(), "at": datetime.now(timezone.utc).isoformat(), "counts": counts}, sort_keys=True))
    return counts


def _operator() -> str:
    try:
        return getpass.getuser().strip() or "unknown"
    except (KeyError, OSError):   # no passwd entry for the uid (a container)
        return "unknown"


def render(counts: dict[str, Any], *, as_json: bool) -> str:
    if as_json:
        return json.dumps(counts, sort_keys=True, indent=2)
    if not any(counts.values()):
        return "Nothing was remembered about this person."
    return "Forgot this person: " + ", ".join(f"{counts[name]} {name.replace('_', ' ')}" for name in sorted(counts))
