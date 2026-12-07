"""brain.ext.connections — the connection tester + DB policy (VAULT-AND-
CONNECTORS §§6–7).

The engine-authority service behind the ``connection_tested`` gate. What it
enforces, MECHANICALLY:

* **Test before trust** (§6): the fixed order is store → TEST → approve →
  use. ``test_connection`` emits ``connection_test_passed/_failed`` through
  the workspace store's verified-event path — the ONLY setter of the
  ``connection_tested`` gate (PLATFORM-CONTRACTS §4.2). Introspection and
  sampling refuse an untested connection.
* **Read-only by contract** (§7.1): the DB probe verifies SELECT works AND
  attempts a rollback-wrapped write EXPECTING refusal — a credential that can
  write fails the test, with the create-a-read-only-user fix in the error.
* **Introspection ≠ query** (§7.2): schemas → tables → columns → row counts →
  FK edges. NO row data. Sampling actual rows is a separate step gated on a
  real ``user_confirmed {subject: db-sample}`` event, capped at
  ``connections_limits.DB_SAMPLE_ROW_CAP``, stored under ``resources/`` as quoted
  untrusted content (§8.4).
* **Sanitized errors** (§4): every error string that leaves this module — the
  result dict, ``last_test``, the workspace event — passes
  ``ext.mcp.sanitize_error`` first.
* **Declared destination only** (research conformance pass 3, G2-sbx-C2; pack
  r18 sandboxing_guardrails C2, HE scenario
  ``sandboxing_guardrails_redirect_to_internal``; INTERNAL-TEAM-VALIDATION-
  DECISION §3 rule 8): a REST probe goes to the exact URL declared with the
  secret in the vault, never to a URL a caller or the model supplies, and it
  follows no redirect — a 3xx answer fails the test before the credential can
  travel to a second host.

Offline posture: SQLite (stdlib) is the fully-exercised engine — a writable
DSN vs a ``?mode=ro`` DSN drives the same read-only-credential logic; the
Postgres/MySQL paths share the probe shape behind lazy vetted-driver imports
(SCAFFOLD-SAFETY §3) and are exercised only by explicit live scripts.
"""

from __future__ import annotations

import base64
import json
import re
import sqlite3
import urllib.error
import urllib.request
import uuid
from contextlib import closing
from typing import TYPE_CHECKING

from brain.ext import connections_limits
from agentogami.api import sanitize_error
from brain.ext.vault import Vault, VaultError, check_destination, make_ref

if TYPE_CHECKING:                                     # no runtime dependency
    from brain.ext.workspace import WorkspaceStore

__all__ = ["test_connection", "introspect_database", "sample_rows", "ConnectionError_"]


class ConnectionError_(ValueError):
    """A connection operation that cannot proceed — reason + fix in the text.

    (Trailing underscore: the bare name would shadow the ``ConnectionError``
    builtin and silently swallow real socket errors in except clauses.)"""


def _quote_ident(name: str) -> str:
    """Safely quote a SQL identifier (table/column name) — SQLite's rule is to
    wrap in double quotes and double any embedded double quote. Identifiers
    cannot be bound parameters, so a table name that is itself hostile (already
    present in a client's schema) must be quoted, not interpolated raw
    (two-agent review 2026-07-10)."""
    return '"' + str(name).replace('"', '""') + '"'


_TESTER = "connection_tester"
_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:")


def _meta(vault: Vault, ws_id: str, name: str) -> dict:
    for m in vault.list_secrets(ws_id):
        if m["name"] == name:
            return m
    raise ConnectionError_(
        f"no secret {name!r} in the vault for this workspace — enter it in "
        "the vault UI first (VAULT-AND-CONNECTORS §6)")


def _resolve(vault: Vault, ws_id: str, name: str, tool: str) -> str:
    ref = make_ref(ws_id, name)
    return vault.resolve(ref, tool=tool, call_id="ct_" + uuid.uuid4().hex[:8],
                         declared_refs=[ref], workspace_id=ws_id)


# --------------------------------------------------------------------------- #
# test_connection (§6 generic sequence; §7.1 DB policy)
# --------------------------------------------------------------------------- #

def test_connection(vault: Vault, store: "WorkspaceStore", ws_id: str,
                    name: str, *, base_url: str | None = None,
                    auth_header: str = "Authorization",
                    auth_scheme: str = "Bearer") -> dict:
    """Probe the connection behind a stored secret; record the verdict.

    Emits ``connection_test_passed`` / ``connection_test_failed`` via the
    store (engine authority — the gate changes HERE, never from a tool result
    or an LLM message) and writes ``last_test`` (sanitized) to the vault.
    A failed test is a RESULT, not an exception; exceptions are misuse
    (unknown secret, no declared destination, a different URL, revoked ref).

    ``base_url`` is accepted only when it equals the destination declared
    with the secret (G2-sbx-C2); anything else is refused before any request
    is made, so no caller — and no model — can point the credential at
    another host."""
    meta = _meta(vault, ws_id, name)
    kind = meta["kind"]
    destination = None
    if kind != "db_dsn":
        destination = _declared_destination(meta, base_url)
    value = _resolve(vault, ws_id, name, _TESTER)
    if kind == "db_dsn":
        ok, error = _test_database(value)
    else:
        ok, error = _test_rest(value, destination, auth_header, auth_scheme,
                               kind)
    error = sanitize_error(error) if error else None
    vault.record_test(ws_id, name, ok=ok, error=error)
    etype = "connection_test_passed" if ok else "connection_test_failed"
    payload = {"name": name, "kind": kind}
    if error:
        payload["error"] = error
    event_id = store.record_event(ws_id, etype, payload)
    return {"ok": ok, "name": name, "kind": kind, "error": error,
            "event_id": event_id}


def _declared_destination(meta: dict, base_url: str | None) -> str:
    """The one URL a REST probe may reach: the destination declared with the
    secret (G2-sbx-C2). A different ``base_url`` is refused, not probed."""
    name = meta.get("name", "")
    declared = meta.get("destination")
    if not declared:
        raise ConnectionError_(
            f"{name!r} has no declared destination — re-enter the secret in the "
            "vault UI with the exact API URL it is for; the test probes only "
            "that URL (INTERNAL-TEAM-VALIDATION-DECISION §3 rule 8)")
    try:
        check_destination(declared)
    except VaultError as exc:
        raise ConnectionError_(f"{name!r}: {exc}") from None
    if base_url and base_url != declared:
        raise ConnectionError_(
            f"the connection test probes only the declared destination of "
            f"{name!r}; another URL is refused (re-enter the secret to change "
            "its destination)")
    return declared


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect: the 3xx answer surfaces as an HTTPError and the
    credential never travels to a second host (G2-sbx-C2)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _test_database(dsn: str) -> tuple[bool, str | None]:
    scheme = dsn.partition("://")[0].lower()
    if scheme == "sqlite":
        connect = _sqlite_connect
    elif scheme in ("postgresql", "postgres"):
        connect = _postgres_connect
    elif scheme == "mysql":
        connect = _mysql_connect
    else:
        raise ConnectionError_(
            f"unsupported DB scheme {scheme!r} — supported: sqlite, "
            "postgresql, mysql (v1 vetted drivers, SCAFFOLD-SAFETY §3)")
    try:
        with closing(connect(dsn)) as conn:
            conn.execute("SELECT 1").fetchone()        # §7.1: SELECT works…
            writable = False
            try:                                        # …and writes REFUSE,
                # BEGIN is for the sqlite autocommit path; on pg/mysql (tx
                # mode) it is a redundant no-op — a failure here must NOT skip
                # the CREATE probe (else a writable cred goes undetected).
                try:
                    conn.execute("BEGIN")
                except Exception:
                    pass
                conn.execute(
                    'CREATE TABLE "_agentogami_write_probe_" (x INTEGER)')
                writable = True
            except Exception:
                pass
            finally:
                try:
                    conn.execute("ROLLBACK")            # undoes it on all paths
                except Exception:
                    pass
    except ConnectionError_:
        raise
    except Exception as exc:
        return False, f"could not connect/read: {type(exc).__name__}: {exc}"
    if writable:
        return False, (
            "the credential can WRITE to the database — connections start "
            "read-only (VAULT-AND-CONNECTORS §7.1). Fix: create a read-only "
            "DB user and re-enter it in the vault. Postgres: CREATE ROLE "
            "agent_ro LOGIN PASSWORD '…'; GRANT SELECT ON ALL TABLES IN "
            "SCHEMA public TO agent_ro. MySQL: GRANT SELECT ON db.* TO "
            "'agent_ro'@'%'. SQLite: append ?mode=ro to the DSN.")
    return True, None


def _sqlite_connect(dsn: str) -> sqlite3.Connection:
    rest = dsn.partition("://")[2]
    path, _, query = rest.partition("?")
    if path.startswith("/"):
        path = path[1:]            # sqlite:///rel · sqlite:////abs · /C:/win
    uri = f"file:{path}" + (f"?{query}" if query else "")
    # isolation_level=None → autocommit, so the §7.1 probe's explicit
    # BEGIN/ROLLBACK is the only transaction in play.
    return sqlite3.connect(uri, uri=True, isolation_level=None,
                           timeout=connections_limits.CONNECTION_TEST_TIMEOUT_S)


def _postgres_connect(dsn: str):        # pragma: no cover — live scripts only
    try:
        import psycopg                  # vetted driver, lazy (SCAFFOLD §3)
    except ImportError as exc:
        raise ConnectionError_(
            "postgresql DSNs need the psycopg driver — pip install "
            "'psycopg[binary]'") from exc
    # autocommit=False (default): the §7.1 write-probe's CREATE runs INSIDE a
    # transaction so the finally-ROLLBACK actually undoes it on a writable
    # credential — autocommit=True committed the probe table and left it behind
    # (adversarial review 2026-07-10). Introspection SELECTs are read-only, so
    # transaction mode + rollback-on-close is equally fine for them.
    conn = psycopg.connect(dsn, connect_timeout=connections_limits.CONNECTION_TEST_TIMEOUT_S)
    return _CursorFacade(conn)


def _mysql_connect(dsn: str):           # pragma: no cover — live scripts only
    try:
        import MySQLdb                  # vetted driver, lazy (SCAFFOLD §3)
    except ImportError as exc:
        raise ConnectionError_(
            "mysql DSNs need the mysqlclient driver — pip install "
            "mysqlclient") from exc
    from urllib.parse import urlparse
    u = urlparse(dsn)
    conn = MySQLdb.connect(
        host=u.hostname or "localhost", port=u.port or 3306,
        user=u.username or "", passwd=u.password or "",
        db=u.path.lstrip("/"),
        connect_timeout=int(connections_limits.CONNECTION_TEST_TIMEOUT_S))
    return _CursorFacade(conn)


class _CursorFacade:                    # pragma: no cover — live scripts only
    """Give DB-API connections the same ``.execute()`` shape sqlite3 has, so
    the probe/introspection code is one code path."""

    def __init__(self, conn) -> None:
        self._conn = conn

    def execute(self, sql: str, params: tuple = ()):
        cur = self._conn.cursor()
        cur.execute(sql, params)
        return cur

    def close(self) -> None:
        self._conn.close()


def _test_rest(value: str, base_url: str, header: str, scheme: str,
               kind: str) -> tuple[bool, str | None]:
    req = urllib.request.Request(base_url, method="GET")
    if kind == "basic":
        req.add_header("Authorization", "Basic " +
                       base64.b64encode(value.encode("utf-8")).decode())
    else:
        req.add_header(header, f"{scheme} {value}".strip())
    try:
        with _OPENER.open(req, timeout=connections_limits.CONNECTION_TEST_TIMEOUT_S):
            return True, None
    except urllib.error.HTTPError as exc:
        if 300 <= exc.code < 400:
            return False, (
                f"the declared destination answered with a redirect (HTTP "
                f"{exc.code}); the test follows no redirect — declare the "
                "final URL instead")
        hint = (" — the credential looks wrong: re-check it in the vault"
                if exc.code in (401, 403) else "")
        return False, f"endpoint rejected the probe (HTTP {exc.code}){hint}"
    except Exception as exc:
        return False, (f"could not reach {base_url}: "
                       f"{type(exc).__name__}: {exc}")


# --------------------------------------------------------------------------- #
# introspection ≠ query (§7.2)
# --------------------------------------------------------------------------- #

def introspect_database(vault: Vault, ws_id: str, name: str) -> dict:
    """Schemas → tables → columns (name/type/nullable) → row COUNTS → FK
    edges. NO ROW DATA — sampling is :func:`sample_rows`, user-approved."""
    meta = _require_tested(vault, ws_id, name)
    if meta["kind"] != "db_dsn":
        raise ConnectionError_(
            f"{name!r} is a {meta['kind']!r} secret — introspection is for "
            "db_dsn connections (VAULT-AND-CONNECTORS §7)")
    dsn = _resolve(vault, ws_id, name, "db_introspector")
    _require_sqlite(dsn, "introspection")
    with closing(_connect_for(dsn)) as conn:
        tables = []
        for (tname,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
                " AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall():
            q = _quote_ident(tname)             # a table name from the client's
            #   OWN schema may itself be hostile (contain a "); quote it safely.
            cols = [{"name": r[1], "type": r[2], "nullable": not r[3]}
                    for r in conn.execute(
                        f'PRAGMA table_info({q})').fetchall()]
            count = conn.execute(
                f'SELECT COUNT(*) FROM {q}').fetchone()[0]
            fks = [{"column": r[3], "ref_table": r[2], "ref_column": r[4]}
                   for r in conn.execute(
                       f'PRAGMA foreign_key_list({q})').fetchall()]
            tables.append({"name": tname, "columns": cols,
                           "row_count": count, "foreign_keys": fks})
    return {"engine": "sqlite", "schemas": [{"name": "main",
                                             "tables": tables}]}


def sample_rows(vault: Vault, store: "WorkspaceStore", ws_id: str, name: str,
                table: str, *, limit: int | None = None) -> dict:
    """User-approved row sampling (§7.2): requires a REAL
    ``user_confirmed {subject: db-sample}`` event; capped at
    ``connections_limits.DB_SAMPLE_ROW_CAP``; sample stored under ``resources/`` as
    quoted untrusted content — never returned inline to the model."""
    _require_tested(vault, ws_id, name)
    if store.confirmed_ref(ws_id, "db-sample") is None:
        raise ConnectionError_(
            "sampling actual rows is a separate, user-approved step "
            "(VAULT-AND-CONNECTORS §7.2) — ask the user to approve a "
            "'db-sample' confirmation first")
    known = {t["name"] for s in introspect_database(vault, ws_id, name)
             ["schemas"] for t in s["tables"]}
    if table not in known:
        # Identifiers cannot be bound parameters — validating against the
        # introspected schema is what keeps a crafted name out of SQL text.
        raise ConnectionError_(
            f"no such table {table!r} — introspection lists: {sorted(known)}")
    cap = connections_limits.DB_SAMPLE_ROW_CAP
    # Clamp to a POSITIVE ceiling regardless of sign: a negative limit is not
    # "unlimited" (SQLite reads LIMIT -1 as no limit — adversarial review
    # 2026-07-10). The cap is a hard ceiling the caller cannot drive negative.
    n = cap if not limit or limit < 1 else min(limit, cap)
    dsn = _resolve(vault, ws_id, name, "db_sampler")
    _require_sqlite(dsn, "sampling")
    with closing(_connect_for(dsn)) as conn:
        # `table` is validated against the introspected schema above; quote it
        # anyway (a schema table name may contain a ") — defense in depth.
        cur = conn.execute(f'SELECT * FROM {_quote_ident(table)} LIMIT ?', (n,))
        names = [d[0] for d in cur.description]
        rows = [dict(zip(names, r)) for r in cur.fetchall()]
    # The workspace filename is DERIVED from the table name — sanitize it (a
    # hostile identifier must not break the resource path or escape it); the
    # true table name is preserved inside the JSON body (two-agent review).
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", table)[:64] or "table"
    rel = f"resources/db-samples/{safe}.json"
    store.write_resource(ws_id, rel, json.dumps({
        "table": table, "connection": name,
        "source": "untrusted-db-content — hostile-content handling applies "
                  "(VAULT-AND-CONNECTORS §8.4)",
        "rows": rows,
    }, default=str, indent=2))
    return {"table": table, "rows": len(rows), "path": rel}


def _require_tested(vault: Vault, ws_id: str, name: str) -> dict:
    meta = _meta(vault, ws_id, name)
    last = meta.get("last_test")
    if not (last and last.get("ok")):
        raise ConnectionError_(
            f"connection {name!r} has not passed test_connection — the order "
            "is fixed: store → test → approve → use (VAULT-AND-CONNECTORS §6)")
    return meta


def _require_sqlite(dsn: str, op: str) -> None:
    """Introspection/sampling SQL is sqlite-shaped (sqlite_master, PRAGMA,
    '?' placeholders). Refusing pg/mysql cleanly beats failing confusingly —
    their information_schema variants ship with the live-connector
    validation, not as untested offline code."""
    if dsn.partition("://")[0].lower() != "sqlite":
        raise ConnectionError_(
            f"{op} currently supports sqlite DSNs only; postgresql/mysql "
            f"{op} lands with the live connector validation (test_connection "
            "already supports them)")


def _connect_for(dsn: str):
    scheme = dsn.partition("://")[0].lower()
    if scheme == "sqlite":
        return _sqlite_connect(dsn)
    if scheme in ("postgresql", "postgres"):    # pragma: no cover
        return _postgres_connect(dsn)
    if scheme == "mysql":                       # pragma: no cover
        return _mysql_connect(dsn)
    raise ConnectionError_(f"unsupported DB scheme {scheme!r}")
