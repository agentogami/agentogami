"""Which stage of a PostgreSQL connection failed, read from structure only.

libpq reports a failed connection as one message (psycopg raises `OperationalError` with no SQLSTATE: the server's error
fields of a refused login are not kept), and AGENTS.md invariant 8 forbids reading a stage out of its words. So once the
driver's own connection has failed, this module walks the same path again, a stage at a time, to the same checked numeric
address (no new DNS lookup), and names the first stage that fails by what each stage gives structurally:

1. TCP: `ConnectionRefusedError` is `database_connection_refused`; a connect or a first answer that does not come in time is
   `database_connection_timed_out`.
2. TLS (production only; `dev` dials loopback without TLS, as the driver does): the server's one-byte answer to the protocol's
   SSLRequest, `N`, is `database_tls_not_offered`; the handshake's `ssl.SSLCertVerificationError.verify_code` is
   `database_tls_name_mismatch` for X509_V_ERR_HOSTNAME_MISMATCH (62) and `database_tls_untrusted` for any other. The TLS check
   is the driver's own: the same trust store, the destination's host name, certificate and name required.
3. The login, inside that verified TLS session: a StartupMessage and the password exchange the server asks for (SCRAM-SHA-256,
   MD5 or cleartext, as libpq answers them), then the SQLSTATE of the server's ErrorResponse: 28P01 is
   `database_login_failed`, 28000 `database_access_refused` (a host-based rule that names databases refuses an unknown
   name this way, before the server says it has none), 3D000 `database_not_found`, 42501 `database_connect_denied`. The password goes only where the
   driver had just sent it, and only after the server's certificate passed; it is never logged or returned.

Anything else (another SQLSTATE, an authentication method this does not speak, a password that is not ASCII, a stage that now
passes) is `None`: the caller answers the plain `database_unavailable`, and says nothing more than it knows. The result is a
code only; no text of the server's reaches a caller.

Ported from nothing: none of the references dials PostgreSQL itself (hermes-agent@0a374d167 reaches a database only through a
driver). The message formats are PostgreSQL's frontend/backend protocol 3.0 (postgresql.org/docs/current/protocol-message-
formats.html); SCRAM-SHA-256 is RFC 5802 with RFC 7677's hash, without channel binding (gs2 header `n,,`), as libpq sends when
it does not bind (fe-auth-scram.c).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import os
import ssl
import struct

__all__ = ["diagnose"]

_SSL_REQUEST = struct.pack("!ii", 8, 80877103)
_PROTOCOL_3 = 196608
_HOSTNAME_MISMATCH = 62   # OpenSSL X509_V_ERR_HOSTNAME_MISMATCH, set by the handshake's own host name check
_SQLSTATES = {"28P01": "database_login_failed", "28000": "database_access_refused",
              "3D000": "database_not_found", "42501": "database_connect_denied"}
_MAX_MESSAGE = 1 << 20    # a startup-phase message is small; anything larger is not a PostgreSQL server's
_TIMEOUT = "database_connection_timed_out"


class _Unknown(Exception):
    """The stage gave nothing structural to name: the caller says `database_unavailable`."""


async def diagnose(*, host: str, address: str, port: int, database: str, user: str, password: str,
                   tls: ssl.SSLContext | None, timeout_s: float) -> str | None:
    """The stable code of the first stage that fails, or None. Bounded by `timeout_s` as a whole."""
    writer = None
    try:
        async with asyncio.timeout(timeout_s):
            try:
                reader, writer = await asyncio.open_connection(address, port)
            except ConnectionRefusedError:
                return "database_connection_refused"
            if tls is not None:
                writer.write(_SSL_REQUEST)
                await writer.drain()
                answer = await reader.readexactly(1)
                if answer == b"N":
                    return "database_tls_not_offered"
                if answer != b"S":
                    return None
                try:
                    await writer.start_tls(tls, server_hostname=host)
                except ssl.SSLCertVerificationError as error:
                    return ("database_tls_name_mismatch" if error.verify_code == _HOSTNAME_MISMATCH
                            else "database_tls_untrusted")
            return await _login(reader, writer, database, user, password)
    except TimeoutError:
        return _TIMEOUT
    except (_Unknown, OSError, EOFError, ValueError, KeyError, struct.error, ssl.SSLError):
        return None
    finally:
        if writer is not None:
            await _close(writer)


async def _close(writer) -> None:
    try:
        if not writer.is_closing():
            writer.write(b"X" + struct.pack("!i", 4))   # Terminate
        writer.close()
        await writer.wait_closed()
    except (OSError, ssl.SSLError, RuntimeError):
        pass


def _cstring(text: str) -> bytes:
    data = text.encode("utf-8")
    if b"\x00" in data:
        raise _Unknown()
    return data + b"\x00"


async def _read(reader) -> tuple[bytes, bytes]:
    kind = await reader.readexactly(1)
    (length,) = struct.unpack("!i", await reader.readexactly(4))
    if not 4 <= length <= _MAX_MESSAGE:
        raise _Unknown()
    return kind, await reader.readexactly(length - 4)


def _sqlstate(body: bytes) -> str | None:
    """The `C` field of an ErrorResponse: a field type byte, then its text, until a zero byte."""
    for field in body.split(b"\x00"):
        if field[:1] == b"C":
            return field[1:].decode("ascii", "replace")
    return None


def _send(writer, kind: bytes, payload: bytes) -> None:
    writer.write(kind + struct.pack("!i", len(payload) + 4) + payload)


async def _login(reader, writer, database: str, user: str, password: str) -> str | None:
    startup = _cstring("user") + _cstring(user) + _cstring("database") + _cstring(database) + b"\x00"
    writer.write(struct.pack("!ii", len(startup) + 8, _PROTOCOL_3) + startup)
    await writer.drain()
    scram = None
    while True:
        kind, body = await _read(reader)
        if kind == b"E":
            return _SQLSTATES.get(_sqlstate(body) or "")
        if kind == b"Z":      # the login works now: whatever failed before is not a stage this can name
            return None
        if kind != b"R":
            continue          # ParameterStatus, BackendKeyData, a notice, NegotiateProtocolVersion
        (code,) = struct.unpack("!i", body[:4])
        data = body[4:]
        if code == 0:         # AuthenticationOk: the database and CONNECT checks come next
            continue
        if not password.isascii():
            return None       # libpq SASLpreps a non-ASCII password; a mismatch here would be our error, not the client's
        if code == 3:
            _send(writer, b"p", _cstring(password))
        elif code == 5:
            inner = hashlib.md5((password + user).encode("utf-8")).hexdigest().encode("ascii")
            _send(writer, b"p", b"md5" + hashlib.md5(inner + data[:4]).hexdigest().encode("ascii") + b"\x00")
        elif code == 10:
            if b"SCRAM-SHA-256" not in data.split(b"\x00"):
                return None
            scram = _Scram(password)
            first = scram.client_first()
            _send(writer, b"p", _cstring("SCRAM-SHA-256") + struct.pack("!i", len(first)) + first)
        elif code == 11 and scram is not None:
            _send(writer, b"p", await asyncio.to_thread(scram.client_final, data))
        elif code == 12 and scram is not None:
            scram.check_server(data)
        else:
            return None       # GSS, SSPI, or a SASL step out of order
        await writer.drain()


class _Scram:
    """RFC 5802 / RFC 7677 client, no channel binding. The username is empty: the server takes the startup message's."""

    def __init__(self, password: str) -> None:
        self._password = password.encode("utf-8")
        self._nonce = base64.b64encode(os.urandom(18)).decode("ascii")
        self._first_bare = f"n=,r={self._nonce}"
        self._server_key = self._auth = None

    def client_first(self) -> bytes:
        return ("n,," + self._first_bare).encode("ascii")

    def client_final(self, server_first: bytes) -> bytes:
        text = server_first.decode("ascii")
        fields = dict(part.split("=", 1) for part in text.split(","))
        if not fields["r"].startswith(self._nonce):
            raise _Unknown()
        salted = hashlib.pbkdf2_hmac("sha256", self._password, base64.b64decode(fields["s"]), int(fields["i"]))
        client_key = hmac.digest(salted, b"Client Key", "sha256")
        without_proof = "c=biws,r=" + fields["r"]
        self._auth = ",".join((self._first_bare, text, without_proof)).encode("ascii")
        signature = hmac.digest(hashlib.sha256(client_key).digest(), self._auth, "sha256")
        proof = bytes(a ^ b for a, b in zip(client_key, signature))
        self._server_key = hmac.digest(salted, b"Server Key", "sha256")
        return (without_proof + ",p=" + base64.b64encode(proof).decode("ascii")).encode("ascii")

    def check_server(self, server_final: bytes) -> None:
        fields = dict(part.split("=", 1) for part in server_final.decode("ascii").split(","))
        expected = hmac.digest(self._server_key, self._auth, "sha256")
        if "v" not in fields or not hmac.compare_digest(base64.b64decode(fields["v"]), expected):
            raise _Unknown()
