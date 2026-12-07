"""04.86: native SQL I/O must end before sealed custody can be released."""
import asyncio
from dataclasses import replace
import socket
import threading

import psycopg
import pytest

from agentogami.adapters.sql import NamedQuery
from agentogami.adapters.sql import postgres as driver_module
from agentogami.testing.db import run_async
from test_sql_connector import sql_database, helper_for, principal
from test_credential_probe_races import (
    api_db, credential_api, credential_root, ALICE, on_the_host, payload, revoke,
)
from agentogami.adapters.sql import PostgresDriver, SqlBinding, SqlHelper
from agentogami.contracts import SecretRef
from agentogami.kernel.policy.revisions import lock_name
from agentogami.kernel.state.advisory import advisory_key
from sqlalchemy import text

pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("method", ["read", "probe"])
def test_sql_deadline_cancels_dns_awaiter_before_late_valid_answer_can_dial(sql_database, monkeypatch, method):
    entered, release, returned = threading.Event(), threading.Event(), threading.Event()
    calls = []
    connect = psycopg.AsyncConnection.connect

    def delayed_dns(host, port):
        entered.set()
        assert release.wait(5), "test must release its DNS worker"
        returned.set()
        return ["127.0.0.1"]  # controlled checked-address seam; only local PG

    async def observed_connect(**kwargs):
        calls.append(True)
        return await connect(**kwargs)

    monkeypatch.setattr(driver_module, "_resolved_http_connect_ips", delayed_dns)
    monkeypatch.setattr(driver_module, "_PROBE_TIMEOUT_MS", 150)
    monkeypatch.setattr(psycopg.AsyncConnection, "connect", observed_connect)
    destination = replace(sql_database.binding.destination, host="sql-deadline.example.test")
    query = NamedQuery("deadline", "SELECT 1 AS value", {}, False, None, 1, 150)
    helper = helper_for(sql_database, binding=replace(sql_database.binding, destination=destination), queries=(query,))

    async def scenario():
        pending = asyncio.create_task(helper.probe(principal()) if method == "probe" else
                                      helper.read(principal(), query.name, {}))
        try:
            # Event wait is only test coordination, never the database worker.
            assert await asyncio.to_thread(entered.wait, 2)
            done, _ = await asyncio.wait({pending}, timeout=1)
            ended_before_dns = bool(done)
        finally:
            release.set()
            outcome = await asyncio.wait_for(pending, 3)
            assert await asyncio.to_thread(returned.wait, 2)
        assert ended_before_dns, "advertised SQL deadline left DNS/driver pending"
        assert calls == [], "a late DNS result dialed after the SQL deadline"
        assert not outcome.ok and outcome.error == "query_cancelled"
        assert sql_database.credential.reveal() not in repr(outcome)

    run_async(scenario())


@pytest.mark.parametrize("method", ["read", "probe"])
@pytest.mark.parametrize("stop", ["deadline", "cancel"])
def test_sql_cancelled_waiter_preserves_replacement_socket_registrations(sql_database, monkeypatch, method, stop):
    execute, close = psycopg.AsyncConnection.execute, psycopg.AsyncConnection.close
    observed, replacements = [], []
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    monkeypatch.setattr(driver_module, "_PROBE_TIMEOUT_MS", 1000)

    async def stalled(conn, statement, *args, **kwargs):
        target = driver_module._READONLY if method == "probe" else "SELECT * FROM (SELECT 1 AS value)"
        if conn.info.user == sql_database.role and str(statement).startswith(target):
            observed.append((conn, asyncio.current_task()))
            await execute(conn, "SET LOCAL statement_timeout = 0")
            return await execute(conn, "SELECT pg_catalog.pg_sleep(5)")
        return await execute(conn, statement, *args, **kwargs)

    async def replace_closed_socket(conn):
        target = bool(observed) and conn is observed[0][0] and not conn.closed
        old_fd = conn.fileno() if target else None
        await close(conn)
        if target:
            # Actual OS handle reuse, no dup/fd substitution or loop patches.
            # Register another local connection before the old task can resume.
            allocation_deadline = asyncio.get_running_loop().time() + .5
            while True:
                candidate = socket.socket()
                if candidate.fileno() == old_fd:
                    break
                candidate.close()
                if asyncio.get_running_loop().time() >= allocation_deadline:
                    raise AssertionError("native regression must obtain actual same-fd reuse")
            candidate.connect(listener.getsockname())
            peer, _ = listener.accept()
            candidate.setblocking(False)
            ready, received = asyncio.Event(), []
            loop = asyncio.get_running_loop()
            def readable():
                received.append(candidate.recv(32))
                loop.remove_reader(candidate.fileno())
                ready.set()
            loop.add_reader(candidate.fileno(), readable)
            loop.add_writer(candidate.fileno(), lambda: None)
            replacements.append((candidate, peer, ready, received, old_fd))

    monkeypatch.setattr(psycopg.AsyncConnection, "execute", stalled)
    monkeypatch.setattr(psycopg.AsyncConnection, "close", replace_closed_socket)

    async def scenario():
        query = NamedQuery("fd_reuse", "SELECT 1 AS value", {}, False, None, 1, 1000)
        helper = helper_for(sql_database, queries=(query,))
        pending = asyncio.create_task(helper.probe(principal()) if method == "probe" else helper.read(principal(), query.name, {}))
        loop = asyncio.get_running_loop()
        try:
            deadline = loop.time() + 2
            while True:
                active = sql_database.admin.execute("SELECT EXISTS(SELECT 1 FROM pg_stat_activity WHERE usename=%s AND state='active' AND query='SELECT pg_catalog.pg_sleep(5)')", (sql_database.role,)).fetchone()[0]
                if active:
                    break
                assert loop.time() < deadline, "test must reach a real native socket wait"
                await asyncio.sleep(.005)
            if stop == "cancel":
                pending.cancel()
            try:
                outcome = await asyncio.wait_for(pending, 2)
            except asyncio.CancelledError:
                assert stop == "cancel"
                outcome = None
            assert observed and observed[0][0].closed and observed[0][1].done()
            assert len(replacements) == 1, "must close the actual native connection exactly once"
            replacement, peer, ready, received, old_fd = replacements[0]
            assert replacement.fileno() == old_fd
            writer_survived = loop.remove_writer(replacement.fileno())
            peer.sendall(b"fd-owner")
            reader_wait = asyncio.create_task(ready.wait())
            done, _ = await asyncio.wait({reader_wait}, timeout=.25)
            if not done:
                reader_wait.cancel()
                await asyncio.gather(reader_wait, return_exceptions=True)
            assert done and received == [b"fd-owner"], "late SQL waiter removed the replacement socket reader"
            assert writer_survived, "late SQL waiter removed the replacement socket writer"
            if stop == "deadline":
                assert not outcome.ok and outcome.error == "query_cancelled"
            else:
                assert outcome is None
        finally:
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            for replacement, peer, _, _, _ in replacements:
                loop.remove_reader(replacement.fileno())
                loop.remove_writer(replacement.fileno())
                replacement.close()
                peer.close()
            listener.close()

    run_async(scenario())


@pytest.mark.parametrize("method", ["read", "probe"])
@pytest.mark.parametrize("stop", ["deadline", "cancel"])
@pytest.mark.parametrize("change", ["policy", "rotation"])
def test_sql_socket_stall_closes_and_drains_before_custody_unlocks(
        api_db, sql_database, tmp_path, monkeypatch, method, stop, change):
    root = credential_root(tmp_path)
    execute = psycopg.AsyncConnection.execute
    cleanup_entered, drain_release = None, None
    observed, closed_at_drain, cancel_calls, rollback_calls = [], [], [], []
    cancel_safe, rollback = psycopg.AsyncConnection.cancel_safe, psycopg.AsyncConnection.rollback

    async def stalled(conn, statement, *args, **kwargs):
        target = driver_module._READONLY if method == "probe" else "SELECT * FROM (SELECT 1 AS value)"
        if conn.info.user == sql_database.role and str(statement).startswith(target):
            observed.append((conn, asyncio.current_task()))
            await execute(conn, "SET LOCAL statement_timeout = 0")
            try:
                # Real PostgreSQL and psycopg socket wait, without a server-side
                # timer hiding the missing total driver deadline.
                return await execute(conn, "SELECT pg_catalog.pg_sleep(5)")
            finally:
                closed_at_drain.append(conn.closed)
                cleanup_entered.set()
                await drain_release.wait()  # prove locks outlive task cleanup
        return await execute(conn, statement, *args, **kwargs)

    async def observed_cancel(conn, *args, **kwargs):
        if observed and conn is observed[0][0]:
            cancel_calls.append(conn.closed)
        return await cancel_safe(conn, *args, **kwargs)

    async def observed_rollback(conn):
        if observed and conn is observed[0][0]:
            rollback_calls.append(conn.closed)
        return await rollback(conn)

    monkeypatch.setattr(psycopg.AsyncConnection, "execute", stalled)
    monkeypatch.setattr(psycopg.AsyncConnection, "cancel_safe", observed_cancel)
    monkeypatch.setattr(psycopg.AsyncConnection, "rollback", observed_rollback)
    monkeypatch.setattr(driver_module, "_PROBE_TIMEOUT_MS", 1500)

    async def scenario():
        nonlocal cleanup_entered, drain_release
        cleanup_entered, drain_release = asyncio.Event(), asyncio.Event()
        async with credential_api(api_db, tmp_path, root) as (client, app, host, model):
            service = app.state.credentials
            actor = (await service._authority.current(host.settings.client_id, "t1", "u1")).principal
            assert (await client.put("/api/credentials/deadline", headers=ALICE, json=payload(sql_database))).status_code == 204
            binding = SqlBinding(actor.client_id, actor.tenant_id, actor.subject_id,
                SecretRef(secret="deadline"), "0", sql_database.binding.destination)
            query = NamedQuery("deadline", "SELECT 1 AS value", {}, False, None, 1, 1500)
            async def allowed(*args):
                return True
            helper = SqlHelper(binding=binding, secrets=service._resolver(actor, "deadline", revision=0),
                driver=PostgresDriver(dev=True), authorize_metadata=allowed, authorize_rows=allowed, queries=(query,))
            pending = asyncio.create_task(helper.probe(actor) if method == "probe" else helper.read(actor, query.name, {}))
            mutation = None
            boundary_at_commit = []
            bounded = False
            try:
                async with host.engine.connect() as connection:
                    for _ in range(200):
                        await connection.execute(text("SELECT pg_stat_clear_snapshot()"))
                        active = (await connection.execute(text("SELECT EXISTS(SELECT 1 FROM pg_stat_activity WHERE usename=:role AND state='active' AND query='SELECT pg_catalog.pg_sleep(5)')"),
                            {"role": sql_database.role})).scalar_one()
                        if active:
                            break
                        await asyncio.sleep(.005)
                    assert active and observed, "the test must reach a real psycopg socket wait"

                async def mutate():
                    result = await (revoke(service, host, actor) if change == "policy" else
                        client.put("/api/credentials/deadline", headers=ALICE, json=payload(sql_database, 0)))
                    conn, task = observed[0]
                    boundary_at_commit.append((conn.closed, task.done()))
                    return result

                mutation = asyncio.create_task(mutate())
                async with host.engine.connect() as connection:
                    for _ in range(100):
                        if change == "policy":
                            key = advisory_key(lock_name(actor.client_id))
                            blocked = (await connection.execute(text("SELECT EXISTS(SELECT 1 FROM pg_locks WHERE locktype='advisory' AND NOT granted AND classid::bigint=:high AND objid::bigint=:low)"),
                                {"high": (key >> 32) & 0xffffffff, "low": key & 0xffffffff})).scalar_one()
                        else:
                            schema = host.engine.get_execution_options()["schema_translate_map"]["cap_credentials"]
                            blocked = (await connection.execute(text("SELECT EXISTS(SELECT 1 FROM pg_locks WHERE relation=to_regclass(:table) AND cardinality(pg_blocking_pids(pid)) > 0)"),
                                {"table": schema + ".sealed"})).scalar_one()
                        if blocked:
                            break
                        await asyncio.sleep(.005)
                    assert blocked and not mutation.done(), "custody must hold policy and owned-row locks during SQL I/O"
                if stop == "cancel":
                    pending.cancel()
                try:
                    await asyncio.wait_for(cleanup_entered.wait(), 2)
                    bounded = True
                except asyncio.TimeoutError:
                    pending.cancel()  # bounded test cleanup for the old driver
                    await asyncio.wait_for(cleanup_entered.wait(), 2)
                conn, task = observed[0]
                assert not mutation.done() and not task.done(), "locks released before the owned driver task terminated"
                if stop == "cancel":
                    pending.cancel()  # a second caller cancellation must not detach cleanup
                    await asyncio.sleep(0)
                    assert not mutation.done() and not pending.done()
            finally:
                drain_release.set()
                if not pending.done() and not cleanup_entered.is_set():
                    pending.cancel()
                try:
                    outcome = await asyncio.wait_for(pending, 3)
                except asyncio.CancelledError:
                    outcome = None
                if mutation is not None:
                    changed = await asyncio.wait_for(mutation, 3)
                    if change == "rotation":
                        assert changed.status_code == 204
            assert bounded, "SQL socket stall exceeded the driver deadline while blocking publication"
            assert closed_at_drain == [True], "pending SQL I/O was cancelled before its socket closed"
            assert boundary_at_commit == [(True, True)], "mutation committed before connection close and driver termination"
            assert cancel_calls == rollback_calls == [], "cleanup started network cancellation/rollback"
            if stop == "cancel":
                assert outcome is None, "explicit caller cancellation must propagate"
            else:
                assert not outcome.ok and outcome.error == "query_cancelled"
                assert sql_database.credential.reveal() not in repr(outcome)
            assert model.requests == []

    on_the_host(root, scenario())


@pytest.mark.parametrize("method", ["read", "probe"])
@pytest.mark.parametrize("stop", ["deadline", "cancel"])
def test_sql_native_connect_handshake_cannot_outlive_driver_deadline(sql_database, monkeypatch, method, stop):
    monkeypatch.setattr(driver_module, "_PROBE_TIMEOUT_MS", 150)

    async def scenario():
        accepted, peer_closed = asyncio.Event(), asyncio.Event()
        peers, handlers = [], []

        async def silent_peer(reader, writer):
            peers.append(writer)
            handlers.append(asyncio.current_task())
            accepted.set()
            try:
                # Consume startup bytes without answering; never log the wire.
                while await reader.read(8192):
                    pass
                peer_closed.set()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(silent_peer, "127.0.0.1", 0)
        destination = replace(sql_database.binding.destination, host="127.0.0.1", port=server.sockets[0].getsockname()[1])
        query = NamedQuery("handshake", "SELECT 1 AS value", {}, False, None, 1, 150)
        helper = helper_for(sql_database, binding=replace(sql_database.binding, destination=destination), queries=(query,))
        pending = asyncio.create_task(helper.probe(principal()) if method == "probe" else helper.read(principal(), query.name, {}))
        ended, closed_before_test_cleanup, outcome = False, False, None
        try:
            await asyncio.wait_for(accepted.wait(), 2)
            if stop == "cancel":
                pending.cancel()
            done, _ = await asyncio.wait({pending}, timeout=1)
            ended = bool(done)
            if ended:
                try:
                    outcome = pending.result()
                except asyncio.CancelledError:
                    assert stop == "cancel"
                try:
                    await asyncio.wait_for(peer_closed.wait(), .5)
                    closed_before_test_cleanup = True
                except asyncio.TimeoutError:
                    pass
        finally:
            server.close()
            await server.wait_closed()
            for writer in peers:
                writer.close()
            for writer in peers:
                await writer.wait_closed()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, *handlers, return_exceptions=True)
        assert ended, "native psycopg connect exceeded the total SQL deadline"
        assert closed_before_test_cleanup, "cancelled native connect retained an open socket"
        if stop == "deadline":
            assert not outcome.ok and outcome.error == "query_cancelled"
        else:
            assert outcome is None, "explicit cancellation must propagate through native connect"

    run_async(scenario())


def test_sql_unpooled_wait_keeps_native_server_errors_sanitized(sql_database, monkeypatch):
    execute = psycopg.AsyncConnection.execute
    owned, native_errors = [], []

    async def observe(conn, *args, **kwargs):
        if conn.info.user == sql_database.role and not owned:
            owned.append((conn, asyncio.current_task()))
        try:
            return await execute(conn, *args, **kwargs)
        except psycopg.errors.DivisionByZero:
            native_errors.append(True)
            raise

    monkeypatch.setattr(psycopg.AsyncConnection, "execute", observe)
    query = NamedQuery("server_error", "SELECT 1 / 0 AS value", {}, False, None, 1, 1000)
    result = run_async(helper_for(sql_database, queries=(query,)).read(principal(), query.name, {}))
    assert native_errors == [True], "the native server error must reach the normal driver path"
    # review 1 (1): the server rejected the statement: its fixed code and SQLSTATE only, never the server's words
    assert (result.error, result.sqlstate) == ("sql_statement_failed", "22012") and not result.ok and result.rows == ()
    assert "zero" not in repr(result)
    assert owned and owned[0][0].closed and owned[0][1].done()
