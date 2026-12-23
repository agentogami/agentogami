"""The one line a host process or a command prints for what stops it (work items 02.42a and 02.45; runtime-hosts.md
section 2 rows 02.42 and 02.45).

`python -m agentogami.hosts` (`__main__.main`) and `agentogami inspect` (`inspect_run.py`) load the same things, in the
same order, and fail in the same ways: a setting missing or refused, a client file missing, a spec refused, a secret
unavailable, a profile not built, a database that does not answer, one that is not migrated, or one that answers with
an error the process does not know. The host alone can also find its API's address taken (`ListenRefused`, 02.42 part
2; a refused token is a `SettingsError`). `refusal_for(error, settings)` is the mapping from each of those to one line
and an exit code, moved out of `__main__.main` unchanged, so a command names the same thing in the same words and the
two cannot drift apart. The caller adds its own prefix (`agentogami: cannot start: `, `agentogami inspect: `).

Each line names what to fix (a variable, a file, a secret's name, where the database URL came from) and never a value,
a URL, a statement or a traceback.

Pattern from hermes-agent@0a374d167 hermes_cli/kanban_output.py:_err (L56-58: the message on stderr and an exit code),
with changes: Hermes's handlers each print their own message; here one function holds every refusal's words.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from sqlalchemy import exc as sa_exc

from agentogami.adapters.secrets import variable_for
from agentogami.contracts import SecretRef, SecretUnavailable, SpecRejected, StateUnavailable
from agentogami.hosts.client import ClientFileMissing, DeployFileRefused
from agentogami.hosts.settings import CLIENT_ROOT_VAR, DATABASE_URL_VAR, HostSettings, SettingsError, database_source
from agentogami.hosts.wiring import DatabaseNotMigrated
from agentogami.kernel.compose import ProfileNotBuilt

__all__ = ["EXIT_SETTINGS", "EXIT_UNAVAILABLE", "REFUSED", "ListenRefused", "Refusal", "ServiceMissing", "refusal_for"]

EXIT_UNAVAILABLE = 1  # the database does not answer
EXIT_SETTINGS = 2  # a setting is missing or refused (the code of a usage error)


class ListenRefused(Exception):
    """The API cannot listen on `AGENTOGAMI_BIND`:`AGENTOGAMI_PORT` (the port is taken, or the address is not this
    machine's): exit 2, one line naming the address, both variables and the system's reason (`__main__._listen`
    words it)."""


class ServiceMissing(Exception):
    """A kernel host needs the optional FastAPI/uvicorn service extra before startup."""


# The errors a load, a bootstrap and a first read raise that this module has a line for, in the order `refusal_for`
# tests them.
REFUSED = (
    SettingsError, ClientFileMissing, SpecRejected, SecretUnavailable, ProfileNotBuilt, ListenRefused, ServiceMissing,
    DatabaseNotMigrated, StateUnavailable, sa_exc.DBAPIError,
)


@dataclass(frozen=True)
class Refusal:
    """What to tell the operator (`why`) and the host's exit code for it (`code`: `EXIT_SETTINGS` or
    `EXIT_UNAVAILABLE`)."""

    why: str
    code: int


def refusal_for(error: BaseException, settings: HostSettings | None) -> Refusal:
    """The line and the exit code for `error`, one of `REFUSED`. `settings` is the settings the process loaded, or
    ``None`` when loading them is what failed (the database's source is then the URL variable)."""
    if isinstance(error, SettingsError):
        return Refusal(str(error), EXIT_SETTINGS)
    if isinstance(error, ClientFileMissing):
        return Refusal(
            f"{error.file} is not in the client's folder {error.root}: start the host in the client's folder, or set "
            f"{CLIENT_ROOT_VAR} to it",
            EXIT_SETTINGS,
        )
    if isinstance(error, DeployFileRefused):   # A file beside the deploy file, in its loader's sentence (names only)
        return Refusal(str(error), EXIT_SETTINGS)
    if isinstance(error, SpecRejected):
        return Refusal(
            f"the spec is refused at {_refused_at(error)}: run agentogami check for the reasons", EXIT_SETTINGS
        )
    if isinstance(error, SecretUnavailable):
        return Refusal(f"{error}: set {variable_for(SecretRef(secret=error.name))}", EXIT_SETTINGS)
    if isinstance(error, ProfileNotBuilt):
        return Refusal(str(error), EXIT_SETTINGS)
    if isinstance(error, (ListenRefused, ServiceMissing)):  # the host's API only: its address/package, never a value
        return Refusal(str(error), EXIT_SETTINGS)
    if isinstance(error, DatabaseNotMigrated):
        return Refusal(str(error), EXIT_UNAVAILABLE)
    if isinstance(error, StateUnavailable):
        source = DATABASE_URL_VAR if settings is None else database_source(settings)
        return Refusal(
            f"the database did not answer; check that the URL from {source} names one that is up", EXIT_UNAVAILABLE
        )
    if isinstance(error, sa_exc.DBAPIError):  # the database answered with an error the process does not know
        return Refusal(
            f"the database refused a statement ({type(error).__name__}, SQLSTATE {_sqlstate(error)}): check the "
            "database role's grants and that the migrations ran",
            EXIT_UNAVAILABLE,
        )
    raise TypeError(f"no refusal line for {type(error).__name__}: it is not one of REFUSED")


def _sqlstate(error: sa_exc.DBAPIError) -> str:
    """The error's SQLSTATE (five characters, as PostgreSQL sends it), or ``unknown``: the one thing of a
    driver's error the host prints, since its message and the statement may name a table or hold a value."""
    state = getattr(getattr(error, "orig", None), "sqlstate", None)
    return state if isinstance(state, str) and re.fullmatch(r"[0-9A-Z]{5}", state) else "unknown"


def _refused_at(error: SpecRejected) -> str:
    """The spec paths `validate` refused (its report's `where`s, in order, once each): paths, never values. What loading and
    putting the agent together refuse are sentences: the place is the path one begins with (`mcp.crm.owner: ...`), and a
    sentence without one is `assembly`, so the line always names a place `hosts/start_refusal.py` can read."""
    report = error.report if isinstance(error.report, dict) else {}
    places = [place for place in map(_place_of, report.get("refusals", ())) if place is not None]
    return ", ".join(dict.fromkeys(places)) or "assembly"


_PLACE = re.compile(r"(capability )?([A-Za-z0-9_][A-Za-z0-9_.\-]{0,127}): ")


def _place_of(refusal: object) -> str | None:
    if isinstance(refusal, dict):
        where = refusal.get("where")
        return where if isinstance(where, str) else None
    found = _PLACE.match(refusal) if isinstance(refusal, str) else None
    return None if found is None else ("capabilities." if found.group(1) else "") + found.group(2)
