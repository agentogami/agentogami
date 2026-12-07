"""The `pg_outage` fault (spec 00 section 4 `agentogami/testing/faults/`; work item 02.14, state-events.md section 5
row 02.14 and section 6 A4 part 1; design I12): a TCP proxy between a test's engine and Postgres that drops
connections on command, so a test proves what the kernel does when the database goes away, and when it goes away
during COMMIT.

The proxy listens on 127.0.0.1 on a port the OS picks and relays to the database the URL names. It drops only the
connections it carries: it never touches the database server, the container, or any other client's connection.
A test points ONLY its own engine at `proxy.url`::

    with PgOutage(schema.url) as proxy:
        engine = replace(schema, url=proxy.url).engine()
        proxy.cut()                  # every open connection is dropped, new ones are refused
        ...                          # the code under test fails closed
        proxy.restore()              # new connections go through again

- `cut()` / `restore()` / `outage()`: the database is down, then back. `cut()` returns once every connection is
  closed, and a connection already dropped stays dead after `restore()`.
- `cut_during_commit(containing=None, landed=True)`: the next COMMIT (of a transaction that sent a statement
  containing `containing`, if given) is the last thing that connection does. With ``landed=True`` the COMMIT
  reaches the server and the server's answer is dropped, so the transaction committed and the client cannot know;
  with ``landed=False`` the connection is dropped before the COMMIT is sent, so nothing committed and the client
  cannot know that either. Both are the "commit outcome unknown" of state-events.md L64.
- `commits` counts every COMMIT a client sent through the proxy, the one it cut included; `cuts` lists the
  `commits` number at each cut, so ``proxy.commits == proxy.cuts[-1]`` says nothing was committed after it.

The proxy reads the frontend side of the protocol (the client's messages) only as far as it needs: it answers an
SSL or GSS encryption request with "N" itself (so the session stays in the clear and the COMMIT can be seen; a
client that insists on TLS is refused), forwards the startup message and every later message whole, and notes the
text of each Query and Parse (`containing`) and each simple-query COMMIT. The server's side is relayed as bytes.

A dropped connection is reset (SO_LINGER 0), which is what a crashed server or a pulled cable looks like to the
client. Every wait is bounded; every thread is a daemon named ``pg-outage-*`` and is ended by `stop()`.

Pattern from hermes-agent@0a374d167 tests/fakes/providers/oauth_token_server.py:TLSInterceptProxy (L346-L418: a
test-owned listener bound to 127.0.0.1 port 0, an accept loop that polls `select` with a stop flag, one thread per
connection, `start`/`stop`/context manager, `url`), with changes: it relays to a database instead of serving
TLS, and the connections can be dropped on command; and tests/fakes/platforms/discord_standin.py:drop_sessions
(L609-L616, "close every gateway socket"; the client reconnects). The frame reading is the PostgreSQL frontend
protocol's (message formats: StartupMessage, SSLRequest, GSSENCRequest, Query, Parse); no benchmark has a
database proxy none.
"""

from __future__ import annotations

import contextlib
import os
import select
import socket
import struct
import threading
from collections.abc import Iterator
from types import TracebackType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy.engine import URL

LOOPBACK = "127.0.0.1"
# NET-NEW (docs/REFERENCE-PARAMETERS.md has no row for a test proxy's waits): how often a relay thread looks at its
# stop flag. Rationale: a `select` returns the moment data arrives, so this only bounds how long a drop takes.
POLL_S = 0.05
# NET-NEW: how long the proxy waits to reach the database, to send to a stuck peer, and for its threads to end.
IO_TIMEOUT_S = 10.0
_CLOSE_DEADLINE_S = 10.0
_DEFAULT_PORT = 5432
# The first four bytes after the length of a message that has no type byte (PostgreSQL protocol, "Message Formats").
_SSL_REQUEST = 80877103
_GSS_ENC_REQUEST = 80877104
# Windows' `struct linger` is two unsigned shorts; POSIX's is two ints. Either way: on, zero seconds = reset on close.
_LINGER_RESET = struct.pack("HH", 1, 0) if os.name == "nt" else struct.pack("ii", 1, 0)


def _reset_close(sock: socket.socket) -> None:
    """Close `sock` so that its peer sees a reset, not an orderly end."""
    with contextlib.suppress(OSError):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, _LINGER_RESET)
    with contextlib.suppress(OSError):
        sock.close()


class PgOutage:
    """A proxy to the database at `upstream` (a SQLAlchemy URL or its string) that can drop its connections.

    `start()` / `stop()`, or a ``with`` block. `url` is `upstream` with the proxy's host and port: connect only
    your own engine through it. Thread-safe: the switches are called from the test's thread (or from inside the
    code under test, on its event loop) while the relay threads run."""

    def __init__(self, upstream: URL | str) -> None:
        from sqlalchemy.engine import make_url  # lazy: agentogami's core installs no dependency, and faults imports here

        self._upstream_url = make_url(upstream)
        if not self._upstream_url.host:
            raise ValueError("the upstream database URL names no host")
        self.upstream = (self._upstream_url.host, self._upstream_url.port or _DEFAULT_PORT)
        self.connections = 0  # accepted and relayed
        self.refused = 0  # accepted and reset, because the proxy was cut
        self.commits = 0
        self.cuts: list[int] = []
        self.port = 0
        self._lock = threading.Lock()
        self._links: set[_Link] = set()
        self._cut = False
        self._armed: _CommitCut | None = None
        self._stop = threading.Event()
        self._listener: socket.socket | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> URL:
        """The upstream URL with this proxy's host and port (its user, password, database and query are kept)."""
        if not self.port:
            raise RuntimeError("the proxy is not started")
        return self._upstream_url.set(host=LOOPBACK, port=self.port)

    # --- life cycle ---

    def start(self) -> PgOutage:
        if self._listener is not None:
            raise RuntimeError("the proxy is already started")
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            listener.bind((LOOPBACK, 0))  # no SO_REUSEADDR: on Windows it lets a second socket take the port
            listener.listen(64)
        except OSError:
            listener.close()
            raise
        self._listener = listener
        self.port = listener.getsockname()[1]
        self._thread = threading.Thread(target=self._accept_loop, name="pg-outage-accept", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        """End the proxy: every connection is dropped, every thread is joined and the listener is closed.
        Idempotent."""
        if self._listener is None or self._stop.is_set():
            return
        self._stop.set()
        with self._lock:
            self._cut = True
            links = list(self._links)
        for link in links:
            link.kill()
        if self._thread is not None:
            self._thread.join(_CLOSE_DEADLINE_S)
        for link in links:
            link.wait_closed()
        self._listener.close()

    def __enter__(self) -> PgOutage:
        return self.start()

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.stop()

    # --- the switches ---

    def cut(self) -> None:
        """The database is down: drop every open connection and refuse new ones until `restore()`. Returns once
        every connection is closed."""
        with self._lock:
            self._cut = True
            links = list(self._links)
        for link in links:
            link.kill()
        for link in links:
            link.wait_closed()

    def restore(self) -> None:
        """The database is back: new connections go through. A connection that was dropped stays dropped."""
        with self._lock:
            self._cut = False

    @contextlib.contextmanager
    def outage(self) -> Iterator[None]:
        """`cut()` on entry and `restore()` on exit, however the body ends."""
        self.cut()
        try:
            yield
        finally:
            self.restore()

    def cut_during_commit(self, containing: str | bytes | None = None, *, landed: bool = True) -> None:
        """Drop the connection of the next COMMIT that goes through (see the module docstring). With `containing`,
        the next COMMIT of a transaction that has sent a statement containing that text (for example
        ``"INSERT INTO messages"``); another transaction's COMMIT goes through untouched. It fires once."""
        needle = containing.encode() if isinstance(containing, str) else containing
        with self._lock:
            self._armed = _CommitCut(needle, landed)

    # --- inside the relay ---

    def _on_commit(self, statements: list[bytes]) -> str:
        """A client sent COMMIT after `statements`: count it and say what to do with it ("forward", "landed"
        or "lost")."""
        with self._lock:
            self.commits += 1
            armed = self._armed
            if armed is None or (armed.containing is not None and not any(armed.containing in s for s in statements)):
                return "forward"
            self._armed = None
            self.cuts.append(self.commits)
            return "landed" if armed.landed else "lost"

    def _forget(self, link: _Link) -> None:
        with self._lock:
            self._links.discard(link)

    def _accept_loop(self) -> None:
        listener = self._listener
        assert listener is not None
        while not self._stop.is_set():
            try:
                ready, _, _ = select.select([listener], [], [], POLL_S)
                if not ready:
                    continue
                client, _ = listener.accept()
            except OSError:
                return
            with self._lock:
                refuse = self._cut
                if refuse:
                    self.refused += 1
                else:
                    self.connections += 1
                    link = _Link(self, client, self.connections)
                    self._links.add(link)
            if refuse:
                _reset_close(client)
            else:
                link.thread.start()


class _CommitCut:
    def __init__(self, containing: bytes | None, landed: bool) -> None:
        self.containing = containing
        self.landed = landed


class _Link:
    """One client connection and its connection to the database: a thread that relays the client's messages and one
    that relays the server's bytes. `dead` ends both; the link thread then closes both sockets, in one place."""

    def __init__(self, proxy: PgOutage, client: socket.socket, number: int) -> None:
        self.proxy = proxy
        self.client = client
        self.upstream: socket.socket | None = None
        self.dead = threading.Event()
        self.closed = threading.Event()
        self.reset = False  # close the client's socket with a reset
        self.drop_reply = False  # the COMMIT is with the server: the next thing it says is not passed on
        self.statements: list[bytes] = []  # the Query and Parse texts of the transaction so far
        self.thread = threading.Thread(target=self._run, name=f"pg-outage-link-{number}", daemon=True)

    def kill(self) -> None:
        """Drop the connection (a reset to the client)."""
        self.reset = True
        self.dead.set()

    def wait_closed(self) -> None:
        if not self.closed.wait(_CLOSE_DEADLINE_S):
            raise RuntimeError("a proxied connection did not close")

    def _run(self) -> None:
        server_side: threading.Thread | None = None
        try:
            self.upstream = socket.create_connection(self.proxy.upstream, timeout=IO_TIMEOUT_S)
            self.client.settimeout(IO_TIMEOUT_S)
            server_side = threading.Thread(target=self._relay_server, name=f"{self.thread.name}-server", daemon=True)
            server_side.start()
            self._relay_client()
        except OSError:
            self.reset = True  # the database could not be reached, or the relay broke: the client sees a drop
        finally:
            self.dead.set()
            if server_side is not None:
                server_side.join(_CLOSE_DEADLINE_S)
            if self.reset:
                _reset_close(self.client)
            else:
                with contextlib.suppress(OSError):
                    self.client.close()
            if self.upstream is not None:
                with contextlib.suppress(OSError):
                    self.upstream.close()
            self.proxy._forget(self)
            self.closed.set()

    def _relay_server(self) -> None:
        upstream = self.upstream
        assert upstream is not None
        try:
            while not self.dead.is_set():
                ready, _, _ = select.select([upstream], [], [], POLL_S)
                if not ready:
                    continue
                data = upstream.recv(65536)
                if not data:
                    return
                if self.drop_reply:  # the server answered the COMMIT it was sent: the client never hears it
                    self.reset = True
                    return
                self.client.sendall(data)
        except OSError:
            pass
        finally:
            self.dead.set()

    def _relay_client(self) -> None:
        upstream = self.upstream
        assert upstream is not None
        pending = bytearray()
        startup = True  # the first message has no type byte
        while not self.dead.is_set():
            ready, _, _ = select.select([self.client], [], [], POLL_S)
            if not ready:
                continue
            data = self.client.recv(65536)
            if not data:
                return
            pending += data
            while (message := _take(pending, startup)) is not None:
                if startup:
                    if int.from_bytes(message[4:8], "big") in (_SSL_REQUEST, _GSS_ENC_REQUEST):
                        self.client.sendall(b"N")  # stay in the clear: the client sends its startup next
                        continue
                    startup = False
                elif not self._note(message):
                    return
                upstream.sendall(message)

    def _note(self, message: bytes) -> bool:
        """Look at one frontend message. False when the connection is to be dropped before it is sent."""
        kind = message[:1]
        if kind == b"Q":
            text = message[5:].rstrip(b"\0")
            verb = text.strip().rstrip(b";").strip().upper()
            if verb == b"COMMIT":
                action = self.proxy._on_commit(self.statements)
                self.statements = []
                if action == "lost":
                    self.reset = True
                    return False
                if action == "landed":
                    self.drop_reply = True
                return True
            if verb == b"ROLLBACK":
                self.statements = []
                return True
            self.statements.append(text)
        elif kind == b"P":  # Parse: statement name, query text, parameter types
            name_end = message.index(b"\0", 5)
            self.statements.append(message[name_end + 1 : message.index(b"\0", name_end + 1)])
        return True


def _take(pending: bytearray, startup: bool) -> bytes | None:
    """The first whole frontend message in `pending`, removed from it, or None when it is not all there yet."""
    if startup:
        if len(pending) < 4:
            return None
        size = int.from_bytes(pending[:4], "big")
    else:
        if len(pending) < 5:
            return None
        size = 1 + int.from_bytes(pending[1:5], "big")
    if len(pending) < size:
        return None
    message = bytes(pending[:size])
    del pending[:size]
    return message
