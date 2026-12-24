"""04.07/D153: unpooled trusted PyMySQL, never a sandbox credential/client.

Only direct SELECT grants on a MySQL 8 account without roles are supported.
Anything ambiguous (including routines and definer views) refuses verification.
"""
from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
import ipaddress
import json
import re
import socket
import ssl
import threading
import time

from agentogami.adapters.http.web import _checked_ip, _resolved_http_connect_ips
from agentogami.contracts import Secret
from . import SqlRefused, SqlResult, _SQL_DEADLINE

_PROBE_TIMEOUT_MS = 30_000
_QUERY_TIMEOUT = 3024   # ER_QUERY_TIMEOUT: MAX_EXECUTION_TIME cut the statement
# The server's answer to a login, by its error number: ER_BAD_DB_ERROR names an unknown database; ER_DBACCESS_DENIED_ERROR is
# what a user with grants on other databases only gets, also for a name that does not exist.
_LOGIN_ERRORS = {1049: 'database_not_found', 1044: 'database_access_refused'}
_DNS_SLOTS = threading.BoundedSemaphore(4)
# NET-NEW: match the four-worker DNS resource bound; refuse excess native work
# immediately, so no credential-bearing job queues behind an unrelated worker.
_NATIVE_SLOTS = threading.BoundedSemaphore(4)
# SHOW GRANTS uses double-quoted names after the ANSI_QUOTES mode set below.
# Each alternative keeps its own delimiter and permits only doubled quote escapes.
_IDENTIFIER = r'(?:`(?:[^`]|``)+`|"(?:[^"]|"")+")'
_ACCOUNT = r'''(?:`(?:[^`]|``)*`|'(?:[^']|'')*'|"(?:[^"]|"")*")'''
_GRANT = re.compile(r'GRANT (USAGE|SELECT(?:, SHOW VIEW)?) ON '
    rf'(?:\*|{_IDENTIFIER})\.(?:\*|{_IDENTIFIER}) TO {_ACCOUNT}@{_ACCOUNT}')


async def _addresses(host, port):
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return [_checked_ip(host)]
    # libc DNS cannot be killed. These bounded workers receive only host/port:
    # no credential, socket, continuation with send authority, or unbounded queue.
    if not _DNS_SLOTS.acquire(blocking=False):
        raise SqlRefused('query_cancelled')
    loop = asyncio.get_running_loop()
    result = loop.create_future()
    def resolve():
        try:
            try:
                value, error = _resolved_http_connect_ips(host, port), None
            except Exception:
                value, error = None, SqlRefused('database_unavailable')
            def deliver():
                if not result.done():
                    if error is None:
                        result.set_result(value)
                    else:
                        result.set_exception(error)
            try:
                loop.call_soon_threadsafe(deliver)
            except RuntimeError:
                pass  # caller's loop ended; no late dial can follow
        finally:
            _DNS_SLOTS.release()
    try:
        threading.Thread(target=resolve, daemon=True).start()
    except BaseException:
        _DNS_SLOTS.release()
        raise
    return await result


class _OwnedSocket:
    """Shutdown the retained socket object; only the drained worker closes it."""
    def __init__(self, sock):
        self.socket, self.stopped = sock, False
        self.lock = threading.Lock()

    def stop(self):
        with self.lock:
            self.stopped = True
            try:
                self.socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def check(self):
        if self.stopped:
            raise SqlRefused('query_cancelled')

    def wrap(self, context, sock, **kwargs):
        # SSL wrapping transfers the fd. Publish its new owner before blocking
        # in the handshake, so cancellation never targets a detached/reused fd.
        with self.lock:
            self.check()
            wrapped = ssl.SSLContext.wrap_socket(context, sock,
                do_handshake_on_connect=False, **kwargs)
            self.socket = wrapped
        wrapped.do_handshake()
        return wrapped


class _OwnedTLS(ssl.SSLContext):
    def wrap_socket(self, sock, **kwargs):
        return self.owner.wrap(self, sock, **kwargs)


class MySQLDriver:
    """One verified TLS connection and total monotonic budget per invocation.

    ca_file is fixed trusted deploy configuration, never model/request input.
    PyMySQL is optional; other SQL/HTTP users do not import it at module load.
    """
    def __init__(self, *, ca_file=None, ssh_tunnel=None):
        self.ca_file = ca_file
        self.ssh_tunnel = ssh_tunnel

    def _work(self, destination, credential, deadline, owned, query, statement, bound, steps=None):
        import pymysql
        from pymysql.constants import CLIENT

        class TLSConnection(pymysql.connections.Connection):
            def _request_authentication(self):
                # PyMySQL 1.1.2 authenticated without TLS when the server did not
                # advertise CLIENT.SSL; 1.2.3 raises its own error. This refusal is
                # named and does not depend on the driver's version.
                if not self.server_capabilities & CLIENT.SSL:
                    raise SqlRefused('database_unavailable')
                super()._request_authentication()

        conn, cursor = None, None
        try:
            owned.check()
            if not isinstance(credential, Secret):
                raise SqlRefused('credential_invalid')
            try:
                raw = json.loads(credential.reveal())
                # a database user may have no password (the value then holds an empty one), never no name
                if (type(raw) is not dict or set(raw) != {'user', 'password'}
                        or any(type(v) is not str for v in raw.values()) or not raw['user']):
                    raise ValueError
            except (ValueError, TypeError):
                raise SqlRefused('credential_invalid') from None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SqlRefused('query_cancelled')
            context = _OwnedTLS(ssl.PROTOCOL_TLS_CLIENT)
            context.owner = owned
            if self.ca_file is None:
                context.load_default_certs()
            else:
                context.load_verify_locations(cafile=self.ca_file)
            conn = TLSConnection(host=destination.host, port=destination.port,
                user=raw['user'], password=raw['password'], database=destination.database,
                ssl=context, charset='utf8mb4', autocommit=True, defer_connect=True,
                connect_timeout=remaining, read_timeout=remaining, write_timeout=remaining,
                local_infile=False, cursorclass=pymysql.cursors.SSCursor)
            owned.socket.settimeout(remaining)
            owned.check()
            try:
                conn.connect(sock=owned.socket)
            except pymysql.err.MySQLError as error:
                code = _LOGIN_ERRORS.get(error.args[0] if error.args else None)
                if code is None:
                    raise
                raise SqlRefused(code) from None
            cursor = conn.cursor()
            def execute(text, values=None, cap=1):
                owned.check()
                cursor.execute(text, values)
                rows = tuple(cursor.fetchmany(cap + 1)) if cursor.description else ()
                if len(rows) > cap:
                    raise SqlRefused('credential_not_readonly')
                return rows
            execute("SET SESSION sql_mode = CONCAT(@@SESSION.sql_mode, ',ANSI_QUOTES')")
            execute('SET SESSION MAX_EXECUTION_TIME = %s', (max(1, int(remaining * 1000)),))
            execute('START TRANSACTION READ ONLY')
            try:
                identity = execute('SELECT CURRENT_USER(), USER(), DATABASE(), CURRENT_ROLE(), @@GLOBAL.mandatory_roles')
                if (len(identity) != 1 or len(identity[0]) != 5
                        or any(type(v) is not str for v in identity[0])
                        or any(not value.startswith(raw['user'] + '@') for value in identity[0][:2])
                        or identity[0][2] != destination.database):
                    raise SqlRefused('credential_identity_changed')
                if identity[0][3:] != ('NONE', ''):
                    raise SqlRefused('credential_not_readonly')
                grants = execute('SHOW GRANTS', cap=256)
                if (not grants or not all(len(row) == 1 and type(row[0]) is str
                        and len(row[0]) <= 4096 and _GRANT.fullmatch(row[0]) for row in grants)
                        or not any(row[0].startswith('GRANT SELECT ') for row in grants)):
                    raise SqlRefused('credential_not_readonly')
                # No executable stored routines or views whose definer can hide
                # extra authority. Missing/unsupported metadata is inconclusive.
                for table, predicate in (('ROUTINES', ''), ('TABLES', " AND TABLE_TYPE <> 'BASE TABLE'")):
                    schema_column = 'ROUTINE_SCHEMA' if table == 'ROUTINES' else 'TABLE_SCHEMA'
                    if execute(f'SELECT COUNT(*) FROM information_schema.{table} WHERE {schema_column}'
                            " NOT IN ('information_schema','performance_schema','mysql','sys')" + predicate) != ((0,),):
                        raise SqlRefused('credential_not_readonly')
            except SqlRefused:
                raise
            except Exception:
                raise SqlRefused('credential_not_readonly') from None
            def page(query, statement, bound):
                owned.check()
                cursor.execute(statement, bound)
                columns = tuple(column[0] for column in cursor.description)
                if len(set(columns)) != len(columns):
                    raise SqlRefused('duplicate_columns')

                # make_db_query_tool(L446-455), with changes: native bound parameters,
                # unbuffered cap+1, principal predicate and an unpooled READ ONLY txn.
                rows = cursor.fetchmany(query.row_cap + 1)
                return SqlResult(True, rows=tuple(dict(zip(columns, row)) for row in rows[:query.row_cap]),
                    columns=columns, capped=len(rows) > query.row_cap)

            if steps is None:
                if query is not None:
                    return page(query, statement, bound)
                # The probe: how many tables the login sees (a view was refused above, so a table is all there is)
                ((tables,),) = execute("SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s"
                                       " AND TABLE_TYPE = 'BASE TABLE'", (destination.schema,))
                if not tables:
                    raise SqlRefused('database_schema_empty')
                return tables
            step = next(steps)
            while True:
                query, statement, bound, recoverable = step
                if recoverable:   # its own, shorter time; only a plan's last statements are recoverable
                    execute('SET SESSION MAX_EXECUTION_TIME = %s', (max(1, query.timeout_ms),))
                try:
                    result = page(query, statement, bound)
                except SqlRefused:
                    raise
                except Exception as error:
                    if not recoverable:
                        raise
                    owned.check()
                    result = SqlResult(False, 'query_cancelled' if getattr(error, 'args', ())[:1] == (_QUERY_TIMEOUT,)
                                       else 'database_unavailable')
                try:
                    step = steps.send(result)
                except StopIteration as done:
                    return done.value
        except SqlRefused:
            raise
        except Exception:
            raise SqlRefused('database_unavailable') from None
        finally:
            # Do not send QUIT/ROLLBACK or drain an unbounded server response.
            # The owned worker has stopped I/O; its object is never pooled/reused.
            if cursor is not None:
                cursor.connection = None
            if conn is not None:
                if conn._result is not None:
                    conn._result.unbuffered_active = False
                conn._force_close()
            owned.socket.close()

    async def _bounded(self, destination, credential, timeout_ms, query=None, statement=None, bound=None, _ssh=None,
                       steps=None):
        if destination.driver != 'mysql':
            raise SqlRefused('driver_unavailable')
        if destination.schema != destination.database:
            raise SqlRefused('credential_scope_unavailable')
        deadline = time.monotonic() + timeout_ms / 1000
        previous = _SQL_DEADLINE.get()
        if previous is not None:
            deadline = min(deadline, previous)
        worker, owned = None, None
        route_scope = AsyncExitStack()
        async def perform():
            nonlocal worker, owned
            if _ssh is not None:
                if self.ssh_tunnel is None:
                    raise SqlRefused('driver_unavailable')
                address, port = await route_scope.enter_async_context(self.ssh_tunnel.open(
                    _ssh[0], destination.port, _ssh[1]))
                addresses = [address]
            else:
                addresses = await _addresses(destination.host, destination.port)
                port = destination.port
            sock = socket.socket(socket.AF_INET6 if ':' in addresses[0] else socket.AF_INET, socket.SOCK_STREAM)
            sock.setblocking(False)
            try:
                # Numeric connect: no ambient proxy or second hostname lookup.
                await asyncio.get_running_loop().sock_connect(sock, (addresses[0], port))
            except BaseException:
                sock.close()  # sock_connect unregistered its own waiter first
                raise
            sock.setblocking(True)
            owned = _OwnedSocket(sock)
            # Reuse _addresses' bounded native-thread admission, not the shared
            # default executor: an unstarted secret-bearing job cannot be drained.
            if not _NATIVE_SLOTS.acquire(blocking=False):
                raise SqlRefused('query_cancelled')
            loop = asyncio.get_running_loop()
            worker = loop.create_future()
            def run():
                try:
                    try:
                        value, error = self._work(destination, credential,
                            deadline, owned, query, statement, bound, steps), None
                    except BaseException as caught:
                        value, error = None, caught
                finally:
                    _NATIVE_SLOTS.release()
                def deliver():
                    if error is None:
                        worker.set_result(value)
                    else:
                        worker.set_exception(error)
                loop.call_soon_threadsafe(deliver)
            try:
                threading.Thread(target=run, daemon=True).start()
            except BaseException:
                _NATIVE_SLOTS.release()
                worker = None
                raise
            return await asyncio.shield(worker)
        token = _SQL_DEADLINE.set(deadline)
        try:
            task = asyncio.create_task(perform())
        finally:
            _SQL_DEADLINE.reset(token)
        try:
            done, _ = await asyncio.wait({task}, timeout=max(0, deadline - time.monotonic()))
            if not done:
                raise SqlRefused('query_cancelled')
            return task.result()
        finally:
            
            # PostgresDriver._bounded, with changes: shutdown synchronous native
            # I/O and drain its shielded worker before releasing credential custody.
            async def stop():
                if owned is not None:
                    owned.stop()
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                if worker is not None:
                    await asyncio.gather(worker, return_exceptions=True)
                if owned is not None:
                    owned.socket.close()  # also covers optional import failure before worker setup
                await route_scope.aclose()  # native auth/query worker is gone before SSH exits
            cleanup = asyncio.create_task(stop())
            cancelled = False
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    cancelled = True
            cleanup.result()
            if cancelled:
                raise asyncio.CancelledError

    async def probe(self, destination, credential, *, _ssh=None):
        return await self._bounded(destination, credential, _PROBE_TIMEOUT_MS, _ssh=_ssh)

    async def read(self, destination, credential, query, statement, bound, *, _ssh=None):
        return await self._bounded(destination, credential, query.timeout_ms, query, statement, bound, _ssh)

    async def read_steps(self, destination, credential, steps, timeout_ms, *, _ssh=None):
        """A plan of fixed statements in ONE verified connection and READ ONLY transaction (`PostgresDriver.read_steps`);
        the plan runs in the connection's worker thread."""
        return await self._bounded(destination, credential, timeout_ms, _ssh=_ssh, steps=steps)
