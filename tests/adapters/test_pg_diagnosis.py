"""A failed PostgreSQL connection names its stage, by structure only.

The kit's database had no TLS while the driver dials verify-full; every test answered `database_unavailable` and the brain told
the client the address was "not reachable from the internet", which was false. Each test here is the attack the stage names: a
local fake server (loopback, no network) plays the server's side of the real driver's connection, and the answer is the stage's
stable code. A failure the diagnosis cannot name structurally stays the plain `database_unavailable`, with nothing more.
"""
from __future__ import annotations

import asyncio
import json
import socket
import ssl
import struct
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from agentogami.adapters.sql import CONNECTION_FAILURES, SqlBinding, SqlDestination, SqlHelper, SqlResult, connection_failure
from agentogami.adapters.sql import postgres
from agentogami.adapters.sql.pg_diagnosis import diagnose
from agentogami.contracts import Principal, PrincipalKind, Secret, SecretRef
from agentogami.testing.db import run_async

HOST = "db.example.com"
USER, PASSWORD = "reader_d603", "synthetic-password-d603"


def _name(common):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common)])


def _cert(subject, issuer_name, issuer_key, public_key, *, ca, dns=None):
    now = datetime.now(timezone.utc)
    builder = (x509.CertificateBuilder().subject_name(_name(subject)).issuer_name(_name(issuer_name))
               .public_key(public_key).serial_number(x509.random_serial_number())
               .not_valid_before(now - timedelta(days=1)).not_valid_after(now + timedelta(days=1))
               .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True))
    if dns:
        builder = builder.add_extension(x509.SubjectAlternativeName([x509.DNSName(dns)]), critical=False)
    return builder.sign(issuer_key, hashes.SHA256())


@pytest.fixture
def pki(tmp_path):
    """A test CA, a server certificate it signed for `HOST`, one it signed for another name, and a self-signed one."""
    def pem(cert):
        return cert.public_bytes(serialization.Encoding.PEM)

    def key_pem(key):
        return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca = _cert(" test CA", " test CA", ca_key, ca_key.public_key(), ca=True)
    (tmp_path / "ca.pem").write_bytes(pem(ca))
    files = {"ca": tmp_path / "ca.pem"}
    for label, dns, signer in (("good", HOST, None), ("other", "other.example.com", None), ("self", HOST, "self")):
        key = ec.generate_private_key(ec.SECP256R1())
        cert = (_cert(dns, dns, key, key.public_key(), ca=False, dns=dns) if signer == "self"
                else _cert(dns, " test CA", ca_key, key.public_key(), ca=False, dns=dns))
        (tmp_path / f"{label}.pem").write_bytes(pem(cert))
        (tmp_path / f"{label}.key").write_bytes(key_pem(key))
        files[label] = (tmp_path / f"{label}.pem", tmp_path / f"{label}.key")
    return files


def _message(kind: bytes, payload: bytes) -> bytes:
    return kind + struct.pack("!i", len(payload) + 4) + payload


def _error(sqlstate: str) -> bytes:
    return _message(b"E", b"SFATAL\x00C" + sqlstate.encode() + b"\x00Msynthetic server words\x00\x00")


@asynccontextmanager
async def fake_server(*, tls=None, login=None, silent=False):
    """A loopback PostgreSQL stand-in. `tls`: None answers the SSLRequest `N`; a (cert, key) pair answers `S` and serves TLS.
    `login`: after the StartupMessage, ask for a cleartext password and end with this SQLSTATE's ErrorResponse."""
    async def handle(reader, writer):
        try:
            if silent:
                await asyncio.sleep(30)
                return
            head = await reader.readexactly(8)
            if head == struct.pack("!ii", 8, 80877103):
                if tls is None:
                    writer.write(b"N")
                    await writer.drain()
                    await reader.read(1)
                    return
                writer.write(b"S")
                await writer.drain()
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.load_cert_chain(*tls)
                await writer.start_tls(context)
                head = await reader.readexactly(8)
            (length,) = struct.unpack("!i", head[:4])
            await reader.readexactly(length - 8)
            writer.write(_message(b"R", struct.pack("!i", 3)))      # AuthenticationCleartextPassword
            await writer.drain()
            kind = await reader.readexactly(1)
            (length,) = struct.unpack("!i", await reader.readexactly(4))
            await reader.readexactly(length - 4)
            assert kind == b"p"
            if login == "28P01":
                writer.write(_error("28P01"))
            else:
                writer.write(_message(b"R", struct.pack("!i", 0)) + _error(login))
            await writer.drain()
        except (OSError, ssl.SSLError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()


def principal():
    return Principal(client_id="client-a", tenant_id="tenant-a", subject_id="staff-a", kind=PrincipalKind.USER,
                     scopes=frozenset())


class Secrets:
    async def resolve(self, ref):
        return Secret(json.dumps({"user": USER, "password": PASSWORD}))


async def allowed(*args):
    return True


def probe(port, monkeypatch, pki=None, *, dev=False, host=HOST, resolve=True):
    """The real driver's probe through the trusted helper, as a connection test runs it. Production mode dials the checked
    address with verify-full; the address check is pointed at loopback and the trust store at the test CA."""
    if not dev and resolve:
        monkeypatch.setattr(postgres, "_resolved_http_connect_ips", lambda name, number: ["127.0.0.1"])
        if pki is not None:
            monkeypatch.setattr(postgres, "trust_store", lambda: str(pki["ca"]))
    binding = SqlBinding("client-a", "tenant-a", "staff-a", SecretRef(secret="db"), "1",
                         SqlDestination(host, port, "shop", "public"))
    helper = SqlHelper(binding=binding, secrets=Secrets(), driver=postgres.PostgresDriver(dev=dev),
                       authorize_metadata=allowed, authorize_rows=allowed)
    return helper.probe(principal())


def test_a_server_that_offers_no_tls_is_named_so_not_unreachable(monkeypatch, pki):
    """The live uc08 case: the address answered, the server had no TLS."""
    async def go():
        async with fake_server() as port:
            return await probe(port, monkeypatch, pki)
    assert run_async(go()) == SqlResult(False, "database_tls_not_offered")


@pytest.mark.parametrize("certificate,code", [("self", "database_tls_untrusted"), ("other", "database_tls_name_mismatch")])
def test_a_certificate_the_driver_refuses_names_why(monkeypatch, pki, certificate, code):
    async def go():
        async with fake_server(tls=pki[certificate]) as port:
            return await probe(port, monkeypatch, pki)
    assert run_async(go()) == SqlResult(False, code)


@pytest.mark.parametrize("sqlstate,code", [("28P01", "database_login_failed"), ("3D000", "database_not_found"),
                                           ("42501", "database_connect_denied"),
                                           ("28000", "database_access_refused")])
def test_a_login_the_server_refuses_inside_verified_tls_is_named_by_its_sqlstate(monkeypatch, pki, sqlstate, code):
    async def go():
        async with fake_server(tls=pki["good"], login=sqlstate) as port:
            return await probe(port, monkeypatch, pki)
    assert run_async(go()) == SqlResult(False, code)


def test_a_closed_port_is_connection_refused():
    async def go():
        with socket.socket() as spare:
            spare.bind(("127.0.0.1", 0))
            port = spare.getsockname()[1]
        return await probe(port, None, dev=True, host="127.0.0.1")
    assert run_async(go()) == SqlResult(False, "database_connection_refused")


def test_a_server_that_never_answers_is_timed_out():
    async def go():
        async with fake_server(silent=True) as port:
            return await diagnose(host=HOST, address="127.0.0.1", port=port, database="shop", user=USER,
                                  password=PASSWORD, tls=ssl.create_default_context(), timeout_s=0.3)
    assert run_async(go()) == "database_connection_timed_out"


def test_a_name_that_does_not_resolve_and_a_private_address_are_named(monkeypatch):
    def unresolved(*args):
        raise socket.gaierror(socket.EAI_NONAME, "synthetic")
    monkeypatch.setattr(socket, "getaddrinfo", unresolved)
    assert run_async(probe(5432, None, host="db.invalid", resolve=False)) == SqlResult(False, "database_name_unresolved")
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.1.2.3", 5432))])
    assert run_async(probe(5432, None, resolve=False)) == SqlResult(False, "database_address_not_public")


def test_an_unknown_refusal_still_says_database_unavailable_and_nothing_more(monkeypatch, pki):
    """53300 (too many connections) is no stage the client fixes on the card: the plain code, no sentence."""
    async def go():
        async with fake_server(tls=pki["good"], login="53300") as port:
            return await probe(port, monkeypatch, pki)
    result = run_async(go())
    assert result == SqlResult(False, "database_unavailable")
    assert connection_failure(result.error) is None


def test_each_stage_has_one_plain_sentence_with_no_place_for_a_secret():
    """The sentence names what to do; it has no placeholder at all, so no user, password or connection string can be put in."""
    assert set(CONNECTION_FAILURES) == {
        "database_name_unresolved", "database_address_not_public", "database_connection_refused",
        "database_connection_timed_out", "database_tls_not_offered", "database_tls_untrusted",
        "database_tls_name_mismatch", "database_login_failed", "database_not_found", "database_connect_denied",
        "database_access_refused", "database_schema_empty", "credential_scope_unavailable"}
    for code, sentence in CONNECTION_FAILURES.items():
        assert "{" not in sentence and sentence.endswith(".") and len(sentence) <= 220, code
        assert connection_failure(code) == sentence
    assert "internet" not in CONNECTION_FAILURES["database_tls_not_offered"]
