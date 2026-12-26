"""Run the kernel's migrations from code (work item 02.10; design section 12.6).

05.46 / release.md section 8: the packaged runner stops at a contract boundary
unless explicitly requested. Expand retains one transaction per revision;
contract uses one transaction for locks, checks, DDL and all revision stamps.
Contract revision bodies must be transactional (no autocommit blocks). Raw
Alembic is an administrator interface, not the guarded deployment command.
"""

from __future__ import annotations

import re
from importlib.metadata import version

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.script.revision import ResolutionError
from alembic.util.exc import CommandError
from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import TERMINAL_RUN_STATUSES

# `package:path`, resolved through the installed package, not the working directory.
SCRIPT_LOCATION = "agentogami.kernel.state:migrations"

# 05.46: explicit declarations for published additive revisions whose bytes
# must remain immutable. New revisions declare migration_kind in their module.
_LEGACY_KINDS = dict.fromkeys(("0001", "0002", "0003", "0004", "0005", "0006"), "expand")


class MigrationRefused(RuntimeError):
    """Safe operator diagnostics: never include stored identities or releases."""


def alembic_config() -> Config:
    """An Alembic config for the kernel's migrations, with no ini file and no database URL."""
    config = Config()
    config.set_main_option("script_location", SCRIPT_LOCATION)
    return config


def head_revision() -> str:
    """The packaged graph's one head: where `upgrade(contract=True)` ends."""
    return ScriptDirectory.from_config(alembic_config()).get_current_head()


async def upgrade(engine: AsyncEngine, *, contract: bool = False) -> None:
    """Apply expand steps, or explicitly contract after retiring old deployments.

    The existing Alembic env accepts our connection. An explicit contract's
    outer transaction deliberately encompasses every revision in this call.
    """
    config = alembic_config()
    async with engine.connect() as connection:
        await connection.run_sync(_upgrade, config, contract)


async def pending_kinds(engine: AsyncEngine) -> list[str | None]:
    """The kind each waiting migration declares, oldest first; None for one that declares none. Changes nothing."""
    async with engine.connect() as connection:
        return await connection.run_sync(_pending_kinds)


def _pending_kinds(connection: Connection) -> list[str | None]:
    return [kind for _, kind in _pending(connection, ScriptDirectory.from_config(alembic_config()))]


def _pending(connection: Connection, scripts: ScriptDirectory) -> list[tuple]:
    current = MigrationContext.configure(connection).get_current_revision()
    try:
        pending = list(reversed(list(scripts.iterate_revisions("head", current))))
    except ResolutionError:
        raise CommandError("database migration history is incompatible; check its revision") from None
    return [(r, getattr(r.module, "migration_kind", _LEGACY_KINDS.get(r.revision))) for r in pending]


def _upgrade(connection: Connection, config: Config, contract: bool = False) -> None:
    config.attributes["connection"] = connection
    scripts = ScriptDirectory.from_config(config)
    if contract:
        # reference's transactional migration path, with an outer transaction: the
        # blocker read, ALL DDL and revision stamps either commit or roll back.
        # Existing old binaries need not cooperate in an advisory-lock protocol.
        try:
            with connection.begin():
                _lock_work(connection)
                _apply(connection, config, scripts, contract=True)
        except DBAPIError as error:
            if getattr(error.orig, "sqlstate", None) == "55P03":
                raise MigrationRefused("contract migration refused: database work is in flight; "
                                       "stop older deployments and prevent restart/traffic before retrying") from None
            raise
    else:
        _apply(connection, config, scripts, contract=False)


def _apply(connection: Connection, config: Config, scripts: ScriptDirectory, *, contract: bool) -> None:
    pending = _pending(connection, scripts)
    if not contract:
        connection.rollback()  # inspection must not encompass Alembic's transactions
    if any(kind not in {"expand", "contract"} for _, kind in pending):
        raise MigrationRefused("every migration must declare expand or contract")
    for revision, kind in pending:
        if kind == "contract":
            if not contract:
                break  # never cross a contract boundary to reach a later expand
            _lock_work(connection)  # also cover tables just created on a fresh DB
            _check_work(connection)
        command.upgrade(config, revision.revision)


def _lock_work(connection: Connection) -> None:
    # READ COMMITTED is pinned by make_engine: after NOWAIT succeeds the next
    # statement sees every writer that committed before this lock was taken.
    names = [name for name in ("alembic_version", "runs", "approvals") if inspect(connection).has_table(name)]
    # The caller's outer transaction releases every earlier lock if a later
    # NOWAIT fails; literal statements keep these administrative locks visible.
    if "alembic_version" in names:
        connection.execute(text("LOCK TABLE alembic_version IN ACCESS EXCLUSIVE MODE NOWAIT"))
    if "runs" in names:
        connection.execute(text("LOCK TABLE runs IN ACCESS EXCLUSIVE MODE NOWAIT"))
    if "approvals" in names:
        connection.execute(text("LOCK TABLE approvals IN ACCESS EXCLUSIVE MODE NOWAIT"))


def _release(value):
    if not isinstance(value, str) or re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value) is None:
        return None
    try:
        return tuple(int(part) for part in value.split("."))
    except ValueError:
        # Interpreter conversion limits also make stored provenance unknown.
        return None


def _check_work(connection: Connection) -> None:
    """05.46 / design 12.6: inspect persisted work under the DDL transaction lock.

    Pattern from hermes-agent@0a374d167 gateway/run_shutdown.py:_describe_active_work
    (1609-1646): enumerate independent work kinds. Unlike its best-effort drain,
    unreadable provenance refuses. This does not retire idle old deployments:
    operators must stop them and prevent restart/traffic before --contract.
    """
    current = _release(version("agentogami"))
    if current is None:
        raise MigrationRefused("contract migration refused: installed core release is unknown")
    terminal = {s.value for s in TERMINAL_RUN_STATUSES}
    blockers = {"nonterminal run(s)": 0, "live worker lease(s)": 0, "pending approval(s)": 0}
    for row in connection.execute(text(
            "SELECT status, core_release, lease_owner IS NOT NULL AND "
            "(lease_expires_at IS NULL OR lease_expires_at > CURRENT_TIMESTAMP) AS live FROM runs")):
        origin = _release(row.core_release)
        if origin is None or origin < current:
            blockers["nonterminal run(s)"] += int(row.status not in terminal)
            blockers["live worker lease(s)"] += int(row.live)
    # Approvals have their own lifecycle: a terminal run does not erase one.
    # A missing/cross-tenant parent is unknown, never evidence of a new release.
    for row in connection.execute(text(
            "SELECT r.core_release FROM approvals a LEFT JOIN runs r ON "
            "r.run_id=a.run_id AND r.client_id=a.client_id AND r.tenant_id=a.tenant_id "
            "WHERE a.status='pending'")):
        origin = _release(row.core_release)
        blockers["pending approval(s)"] += int(origin is None or origin < current)
    if any(blockers.values()):
        description = ", ".join(f"{count} {kind}" for kind, count in blockers.items() if count)
        raise MigrationRefused(f"contract migration refused: older release or unknown origin: {description}; "
                               "stop older deployments and prevent restart/traffic before retrying")
