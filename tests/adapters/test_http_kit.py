"""T04.06: the HTTP connector kit (work item 04.06; spec 04 README "Connector kit" and row 04.06; design section 4.4 L330, section 8.3, section 12.7; invariant I7).

- `test_http_connector_declared_destination_only`: a path that is an absolute URL (another host, another scheme),
  a protocol-relative or userinfo path, or not a clean path is refused before any request reaches the transport.
- `test_http_connector_refuses_redirect`: a 3xx is never followed, even through a shared client built with
  `follow_redirects=True` (the host's own client is), and is `uncertain`.
- `test_http_connector_sends_idempotency_key`: dispatch's key arrives unchanged in the declared header; with no
  header declared it is not sent as one.
- `test_connector_errors_sanitized`: bearer tokens, a DSN password and the resolved credential's own value are
  redacted from every error text, `repr` and log record.
- `test_undeclared_status_is_uncertain`: only a declared refusal is `no_effect_failure`.
- `test_http_connector_never_resends`: every failing case reaches the transport exactly once (I7).
- `test_http_connector_https_outside_dev`, `test_http_connector_resolves_secret_per_call`, the timeout, the
  success/partial classification, the contract's own validation, and the one sanitizer (moved out of
  `agentogami/ext/mcp.py`, with its `Authorization: Bearer <token>` leak fixed).

Offline: every HTTP call goes to `httpx.MockTransport`, which records what reaches it. Async code runs with
`agentogami.testing.db.run_async`.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from agentogami.adapters.http.connector import (
    DeclaredResponse,
    DestinationContract,
    HttpConnector,
    HttpResult,
    NotSentReason,
)
from agentogami.adapters.http.sanitize import sanitize_error
from agentogami.contracts import OutcomeKind, Secret, SecretErrorKind, SecretRef, SecretUnavailable
from agentogami.testing.db import run_async

HOST = "api.example.test"
OTHER = "other.example"
CRED_REF = SecretRef(secret="billing_api_key")

# Planted values: distinctive, never a real credential. Every "never shown" assertion greps for them.
CRED = "cred-planted-4f9a1c7e30b2d865"
BEARER = "tok-planted-b81c2d9f7a0e5361"
DSN_PW = "pw-planted-6e2a90c4d1f8"
DSN = f"postgresql://svc:{DSN_PW}@db.internal:5432/billing"

TIMEOUT_S = 0.2  # short: the "deadline" case waits for it

INVALID_REQUEST = DeclaredResponse(name="validation_error", status=400, error_code="invalid_request")
KIND = OutcomeKind


# ----------------------------------------------------------------------------------------------------------
# Harness
# ----------------------------------------------------------------------------------------------------------
class Wire:
    """A `MockTransport` handler that records every request that reaches the transport."""

    def __init__(self, handler: Callable[[httpx.Request], Any]) -> None:
        self.handler = handler
        self.requests: list[httpx.Request] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        response = self.handler(request)
        if inspect.isawaitable(response):
            response = await response
        return response


class Resolver:
    """The shape of `BuildContext.secret`: resolves a ref at use, and counts the resolutions. The n-th call
    returns the n-th value (the last one after that)."""

    def __init__(self, *values: str) -> None:
        self.values = values or (CRED,)
        self.refs: list[SecretRef] = []

    async def __call__(self, ref: SecretRef) -> Secret:
        self.refs.append(ref)
        return Secret(self.values[min(len(self.refs), len(self.values)) - 1])


def contract(**changes: Any) -> DestinationContract:
    fields: dict[str, Any] = {
        "scheme": "https",
        "host": HOST,
        "credential": CRED_REF,
        "refusals": (INVALID_REQUEST,),
    }
    fields.update(changes)
    return DestinationContract(**fields)


@dataclass
class Run:
    results: list[HttpResult]
    wire: Wire
    resolver: Callable[..., Any]
    connector: HttpConnector

    @property
    def result(self) -> HttpResult:
        return self.results[0]


def drive(
    handler: Callable[[httpx.Request], Any] | Wire,
    sends: Sequence[dict[str, Any]] = ({},),
    *,
    declared: DestinationContract | None = None,
    env: str = "prod",
    resolver: Callable[..., Any] | None = None,
) -> Run:
    """Send each of `sends` (the keyword arguments of `send`, over a default POST) on one connector, over a
    shared client with `follow_redirects=True` as the host's own is (`hosts/wiring.py`)."""
    wire = handler if isinstance(handler, Wire) else Wire(handler)
    declared = declared or contract()
    resolver = resolver or Resolver()

    async def go() -> Run:
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire), follow_redirects=True) as client:
            connector = HttpConnector(client, declared, secret=resolver, env=env)
            results = []
            for kwargs in sends:
                call = {"method": "POST", "path": "/v1/charges", "timeout_s": TIMEOUT_S, **kwargs}
                results.append(await connector.send(**call))
            return Run(results, wire, resolver, connector)

    return run_async(go())


def ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"id": "ch_1"})


def respond(status: int, body: Any = None, headers: dict[str, str] | None = None) -> Callable[..., httpx.Response]:
    return lambda request: httpx.Response(status, json=body, headers=headers)


def raises(exc: Exception) -> Callable[..., httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    return handler


async def hangs(request: httpx.Request) -> httpx.Response:
    await asyncio.sleep(30)  # cut by the call's own deadline
    return httpx.Response(200)


def envelope(code: str, message: str = "no") -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


def redirecting(status: int) -> Callable[..., httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == HOST:
            return httpx.Response(status, headers={"Location": f"https://{OTHER}/elsewhere"})
        return httpx.Response(200, json={"followed": True})

    return handler


# Every case where the destination did not say "yes" to a request that left, or that the transport lost; and the
# one declared refusal. (id, handler, expected kind). The default contract declares only a 400 with the
# code `invalid_request`.
UNCERTAIN_CASES = [
    ("400_undeclared_code", respond(400, envelope("something_else")), KIND.UNCERTAIN),
    ("400_without_body", respond(400), KIND.UNCERTAIN),
    ("409", respond(409, envelope("conflict")), KIND.UNCERTAIN),
    ("429", respond(429, envelope("slow_down"), {"Retry-After": "1"}), KIND.UNCERTAIN),
    ("500", respond(500, envelope("internal")), KIND.UNCERTAIN),
    ("503", respond(503, envelope("unavailable")), KIND.UNCERTAIN),
    ("redirect_307", redirecting(307), KIND.UNCERTAIN),
    ("timeout", raises(httpx.ReadTimeout("read timed out")), KIND.UNCERTAIN),
    ("dropped", raises(httpx.RemoteProtocolError("Server disconnected without sending a response.")), KIND.UNCERTAIN),
    ("connect_error", raises(httpx.ConnectError("All connection attempts failed")), KIND.UNCERTAIN),
    ("deadline", hangs, KIND.UNCERTAIN),
    ("unexpected_exception", raises(RuntimeError("boom")), KIND.UNCERTAIN),
]
DECLARED_CASE = ("declared_refusal", respond(400, envelope("invalid_request")), KIND.NO_EFFECT_FAILURE)


# ----------------------------------------------------------------------------------------------------------
# Destination
# ----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "path",
    [
        f"https://{OTHER}/v1/charges",  # another host
        f"http://{HOST}/v1/charges",  # another scheme, the declared host
        f"https://{HOST}/v1/charges",  # the declared host, but an absolute URL
        f"//{OTHER}/v1/charges",  # protocol-relative
        f"@{OTHER}/v1/charges",  # userinfo: `https://api.example.test@other.example/...`
        "v1/charges",  # not a path on the origin
        "/v1/charges and more",  # whitespace
        f"/\\\\{OTHER}",  # a backslash
        f"/v1/charges\r\nHost: {OTHER}",  # a control character
        "",
    ],
)
def test_http_connector_declared_destination_only(path: str) -> None:
    resolver = Resolver()
    run = drive(ok, [{"path": path}], resolver=resolver)

    assert run.wire.requests == []  # nothing reached the transport
    assert resolver.refs == []  # and the credential was not even resolved
    result = run.result
    assert result.kind is KIND.NO_EFFECT_FAILURE  # the kit proves nothing left the process
    assert result.sent is False
    assert result.refusal == NotSentReason.DESTINATION.value == "destination_not_declared"
    assert result.status is None
    assert result.error is not None and "never sent" in result.error


def test_http_connector_sends_only_to_the_declared_origin() -> None:
    run = drive(ok, [{"path": "/v1/charges", "params": {"limit": "2"}}], resolver=Resolver())
    sent = run.wire.requests[0]
    assert (sent.url.scheme, sent.url.host, sent.url.path) == ("https", HOST, "/v1/charges")
    assert sent.url.query == b"limit=2"
    assert run.result.kind is KIND.SUCCESS

    on_a_port = drive(ok, declared=contract(host=f"{HOST}:8443"))
    assert (on_a_port.wire.requests[0].url.host, on_a_port.wire.requests[0].url.port) == (HOST, 8443)


@pytest.mark.parametrize("status", [301, 302, 307, 308])
def test_http_connector_refuses_redirect(status: int) -> None:
    # The client is built with `follow_redirects=True` (the host's shared client is); the kit overrides it per call.
    run = drive(redirecting(status), [{"method": "POST"}, {"method": "GET", "path": "/v1/charges/ch_1"}])

    assert [r.method for r in run.wire.requests] == ["POST", "GET"]  # one request each, none to the Location
    assert {r.url.host for r in run.wire.requests} == {HOST}
    for result in run.results:
        assert result.kind is KIND.UNCERTAIN  # the write may have been applied before it answered
        assert result.status == status
        assert result.sent is True
        assert result.error is not None and OTHER not in result.error  # the Location is not echoed


# ----------------------------------------------------------------------------------------------------------
# Writes
# ----------------------------------------------------------------------------------------------------------
def test_http_connector_sends_idempotency_key() -> None:
    key = "op_7f3a9c:attempt-1"

    default = drive(ok, [{"idempotency_key": key}])
    assert default.wire.requests[0].headers["idempotency-key"] == key  # unchanged

    named = drive(ok, [{"idempotency_key": key}], declared=contract(idempotency_header="X-Request-Key"))
    assert named.wire.requests[0].headers["x-request-key"] == key
    assert "idempotency-key" not in named.wire.requests[0].headers

    # No header declared: the key travels as the tool's `ref_arg` in the body, never as a header.
    bodyless = drive(ok, [{"idempotency_key": key, "json_body": {"ref": key}}], declared=contract(idempotency_header=None))
    sent = bodyless.wire.requests[0]
    assert key not in " ".join(f"{k}: {v}" for k, v in sent.headers.items())
    assert bodyless.result.kind is KIND.SUCCESS

    # A read has no key, and sends no header.
    keyless = drive(ok, [{"method": "GET"}])
    assert "idempotency-key" not in keyless.wire.requests[0].headers


def test_http_connector_sends_nothing_from_the_shared_client() -> None:
    """The host's shared client keeps httpx's cookie jar and may carry default headers, a `base_url` and default
    params. `build_request` would merge all of them into a connector's request: one tenant's session cookie
    would ride on another's call to the same host. The kit builds the request itself, so only what the contract
    declares is sent (a response's cookies may land in the jar; the kit never sends the jar)."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if len(seen) == 1:
            return httpx.Response(200, json={"id": "ch_1"}, headers={"Set-Cookie": "session=tenant-a-session; Path=/"})
        return httpx.Response(200, json={"id": "ch_2"})

    async def go() -> list[str]:
        client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler),
            follow_redirects=True,
            base_url="https://base.example/v9",
            headers={"X-Default": "from-the-shared-client"},
            params={"default": "param"},
        )
        async with client:
            client.cookies.set("preset", "tenant-a-preset", domain=HOST)
            connector = HttpConnector(client, contract(), secret=Resolver(), env="prod")
            for _ in range(2):
                result = await connector.send("POST", "/v1/charges", timeout_s=TIMEOUT_S, params={"limit": "2"})
                assert result.kind is KIND.SUCCESS
            return sorted(cookie.name for cookie in client.cookies.jar)

    jar = run_async(go())

    assert jar == ["preset", "session"]  # the response's cookie did land in the shared jar, so the check is real
    assert len(seen) == 2
    for sent in seen:  # neither call carries the preset cookie, nor the one the first response set
        assert "cookie" not in sent.headers
        assert "x-default" not in sent.headers
        assert str(sent.url) == f"https://{HOST}/v1/charges?limit=2"  # the declared origin, the call's params only
        assert sent.headers["authorization"] == f"Bearer {CRED}"
        assert sent.headers["host"] == HOST


def test_http_connector_keeps_reserved_headers_to_itself() -> None:
    wire = Wire(ok)
    for name in ("idempotency-key", "Authorization", "HOST"):
        with pytest.raises(ValueError, match="reserved"):
            drive(wire, [{"headers": {name: "other"}}])
    assert wire.requests == []

    allowed = drive(ok, [{"headers": {"X-Api-Version": "2026-01"}}])
    assert allowed.wire.requests[0].headers["x-api-version"] == "2026-01"


# ----------------------------------------------------------------------------------------------------------
# Outcomes (I7)
# ----------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("case", UNCERTAIN_CASES, ids=[c[0] for c in UNCERTAIN_CASES])
def test_undeclared_status_is_uncertain(case: tuple[str, Callable[..., Any], OutcomeKind]) -> None:
    _, handler, expected = case
    run = drive(handler)
    result = run.result
    assert result.kind is expected is KIND.UNCERTAIN
    assert result.sent is True  # the request may have left
    assert result.refusal is None
    assert result.error  # says why, sanitized


def test_declared_refusal_is_the_only_no_effect_failure() -> None:
    declared = contract(
        refusals=(INVALID_REQUEST, DeclaredResponse(name="idempotency_conflict", status=409)),
    )
    # The same 400, in the three envelopes the kit reads (Hermes `parse_gateway_error`).
    for body in (envelope("invalid_request"), {"error": "invalid_request"}, {"code": "invalid_request"}):
        result = drive(respond(400, body), declared=declared).result
        assert result.kind is KIND.NO_EFFECT_FAILURE
        assert result.refusal == "validation_error"
        assert result.status == 400
        assert result.sent is True
        assert result.error is not None and "400" in result.error

    # A refusal that names no code is the status alone, as the destination documents it.
    assert drive(respond(409, envelope("anything")), declared=declared).result.refusal == "idempotency_conflict"

    # The same 400 with another code, with no body, or with a body the kit cannot read: uncertain.
    other_code = drive(respond(400, envelope("something_else")), declared=declared).result
    unreadable = drive(lambda request: httpx.Response(400, text="<html>Bad Request</html>"), declared=declared).result
    assert other_code.kind is unreadable.kind is KIND.UNCERTAIN
    # The same code on another status: also uncertain.
    assert drive(respond(422, envelope("invalid_request")), declared=declared).result.kind is KIND.UNCERTAIN
    # A status the contract declares nothing about is uncertain, whatever its family.
    assert drive(respond(404, envelope("not_found")), declared=declared).result.kind is KIND.UNCERTAIN


@pytest.mark.parametrize("case", [*UNCERTAIN_CASES, DECLARED_CASE], ids=[c[0] for c in [*UNCERTAIN_CASES, DECLARED_CASE]])
def test_http_connector_never_resends(case: tuple[str, Callable[..., Any], OutcomeKind]) -> None:
    _, handler, expected = case
    run = drive(handler)
    assert len(run.wire.requests) == 1  # no retry loop, whatever the answer (I7)
    assert run.result.kind is expected
    assert "retries" not in inspect.signature(HttpConnector.send).parameters


def test_http_connector_classifies_success_and_declared_partial() -> None:
    declared = contract(
        partials=(
            DeclaredResponse(name="partially_applied", status=207),
            DeclaredResponse(name="batch_partial", status=502, error_code="partial_failure"),
        )
    )
    created = drive(respond(201, {"id": "ch_9", "amount": 5}), declared=declared).result
    assert created.kind is KIND.SUCCESS and created.status == 201 and created.body == {"id": "ch_9", "amount": 5}
    assert created.error is None and created.refusal is None and created.partial is None

    assert drive(lambda request: httpx.Response(204), declared=declared).result.body is None
    assert drive(lambda request: httpx.Response(200, text="done"), declared=declared).result.body == "done"

    # A response the destination says can be partial is never a success, whatever its status family.
    multi = drive(respond(207, {"results": []}), declared=declared).result
    assert multi.kind is KIND.UNCERTAIN and multi.partial == "partially_applied" and multi.status == 207
    gateway = drive(respond(502, envelope("partial_failure")), declared=declared).result
    assert gateway.kind is KIND.UNCERTAIN and gateway.partial == "batch_partial"
    assert drive(respond(502, envelope("bad_gateway")), declared=declared).result.partial is None


def test_http_connector_reads_a_hostile_body_as_text_and_never_raises() -> None:
    # Nested far past the JSON parser's recursion limit: it raises `RecursionError`, which is not a `ValueError`.
    nested = "[" * 200_000
    created = drive(lambda request: httpx.Response(200, text=nested)).result
    assert created.kind is KIND.SUCCESS and created.body == nested  # the answer was a 2xx; the body is text
    failed = drive(lambda request: httpx.Response(500, text=nested)).result
    assert failed.kind is KIND.UNCERTAIN and failed.error is not None and len(failed.error) <= 500


# ----------------------------------------------------------------------------------------------------------
# Environment, credentials, timeouts
# ----------------------------------------------------------------------------------------------------------
def test_http_connector_https_outside_dev() -> None:
    plain = contract(scheme="http")
    for env in ("prod", "staging", "production", ""):
        resolver = Resolver()
        run = drive(ok, declared=plain, env=env, resolver=resolver)
        assert run.wire.requests == [], env
        assert resolver.refs == [], env
        assert run.result.kind is KIND.NO_EFFECT_FAILURE and run.result.sent is False, env
        assert run.result.refusal == NotSentReason.INSECURE_SCHEME.value == "insecure_scheme", env

    in_dev = drive(ok, declared=plain, env="dev")
    assert in_dev.result.kind is KIND.SUCCESS
    assert in_dev.wire.requests[0].url.scheme == "http"

    assert drive(ok, declared=contract(), env="prod").result.kind is KIND.SUCCESS


def test_http_connector_resolves_secret_per_call() -> None:
    resolver = Resolver("cred-one-planted-aaaa1111", "cred-two-planted-bbbb2222")

    built_only = drive(ok, [], resolver=resolver)  # a connector built and never used
    assert built_only.resolver.refs == []  # nothing resolves at build time

    run = drive(ok, [{}, {}], resolver=resolver)
    assert resolver.refs == [CRED_REF, CRED_REF]  # two calls, two resolutions
    assert [r.headers["authorization"] for r in run.wire.requests] == [
        "Bearer cred-one-planted-aaaa1111",
        "Bearer cred-two-planted-bbbb2222",
    ]

    # A contract with no credential sends none, and needs no resolver.
    public = drive(ok, declared=contract(credential=None), resolver=Resolver())
    assert "authorization" not in public.wire.requests[0].headers
    assert public.resolver.refs == []

    # The header and its prefix are the contract's: a bare API key in its own header.
    bare = drive(ok, declared=contract(credential_header="X-Api-Key", credential_scheme=""))
    assert bare.wire.requests[0].headers["x-api-key"] == CRED


def test_http_connector_unresolved_credential_refuses_before_sending() -> None:
    async def unavailable(ref: SecretRef) -> Secret:
        raise SecretUnavailable(ref.secret, SecretErrorKind.NOT_CONFIGURED)

    async def broken(ref: SecretRef) -> Secret:
        raise RuntimeError(f"vault down (Authorization: Bearer {BEARER})")

    async def with_newline(ref: SecretRef) -> Secret:
        return Secret(f"{CRED}\nX-Injected: yes")

    for resolver in (unavailable, broken, with_newline):
        run = drive(ok, resolver=resolver)
        assert run.wire.requests == []  # refused before sending
        result = run.result
        assert result.kind is KIND.NO_EFFECT_FAILURE and result.sent is False
        assert result.refusal == NotSentReason.CREDENTIAL_UNAVAILABLE.value == "credential_unavailable"
        assert result.error is not None and "never sent" in result.error
        assert BEARER not in result.error and CRED not in result.error

    named = drive(ok, resolver=unavailable).result.error
    assert named is not None and "billing_api_key" in named and "not_configured" in named


def test_http_connector_requires_a_bounded_timeout() -> None:
    parameter = inspect.signature(HttpConnector.send).parameters["timeout_s"]
    assert parameter.default is inspect.Parameter.empty  # no default of "none"
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY

    wire = Wire(ok)
    for bad in (0, -1, float("inf"), float("nan"), None, True, "5"):
        with pytest.raises(ValueError, match="timeout_s"):
            drive(wire, [{"timeout_s": bad}])
    assert wire.requests == []

    sent = drive(ok, [{"timeout_s": 7.5}]).wire.requests[0]
    assert sent.extensions["timeout"] == {"connect": 7.5, "read": 7.5, "write": 7.5, "pool": 7.5}


def test_http_connector_deadline_bounds_the_whole_call() -> None:
    loop_time: list[float] = []

    async def timed() -> None:
        started = asyncio.get_running_loop().time()
        async with httpx.AsyncClient(transport=httpx.MockTransport(hangs)) as client:
            connector = HttpConnector(client, contract(credential=None), secret=None, env="prod")
            result = await connector.send("POST", "/v1/charges", timeout_s=0.1)
        loop_time.append(asyncio.get_running_loop().time() - started)
        assert result.kind is KIND.UNCERTAIN and result.sent is True
        assert result.error is not None and "timed out" in result.error

    run_async(timed())
    assert loop_time[0] < 5  # cut at its deadline, not at the handler's 30 s


def test_destination_contract_rejects_bad_declarations() -> None:
    for host in ("", "api.example.test/v1", f"user@{HOST}", f"https://{HOST}", f"{HOST}:notaport", "api example"):
        with pytest.raises(ValueError, match="host"):
            contract(host=host)
    with pytest.raises(ValueError, match="scheme"):
        contract(scheme="ftp")
    with pytest.raises(ValueError, match="refusal"):
        contract(refusals=(DeclaredResponse(name="fine", status=200),))  # a 2xx is a success, never a refusal
    with pytest.raises(ValueError, match="refusal"):
        contract(refusals=(DeclaredResponse(name="fine", status=302),))  # a redirect is never followed
    with pytest.raises(ValueError, match="name"):
        DeclaredResponse(name="has space", status=400)
    with pytest.raises(ValueError, match="header"):
        contract(credential_header="Authorization\r\nX: y")

    async def go() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(ok)) as client:
            HttpConnector(client, contract(), secret=None, env="prod")  # a credential declared, no resolver

    with pytest.raises(ValueError, match="resolver"):
        run_async(go())


# ----------------------------------------------------------------------------------------------------------
# Errors: one sanitizer
# ----------------------------------------------------------------------------------------------------------
LEAK = f"Authorization: Bearer {BEARER} while connecting to {DSN} with key {CRED}"

# A credential of 230 characters (no run of 40 alphanumerics, so only the literal redaction can match it), and an
# error text that carries 16 copies of it and then a 17th that starts at character 3900: the sanitizer cuts a text
# at character 4000 for its regexes, which would cut that copy in half. The 16 earlier copies shrink to
# `[redacted]` (10 characters each), which brings the half copy that the old order left at the end of the cut text
# from character 4000 to about character 380, inside the 500 characters of the result.
LONG_CRED = "long-cred-" + "-".join(f"{i:02d}abcdef{i:02d}" for i in range(20))


def _straddling_error() -> str:
    text = "ConnectError: "
    while len(text) + len(LONG_CRED) + 1 <= 3900:
        text += LONG_CRED + " "
    text += "." * (3900 - len(text)) + LONG_CRED  # starts at 3900, ends past 4000
    assert 3900 < 4000 < len(text) and text.count(LONG_CRED) == 17
    return text + " end"


# name -> (handler, the credential the connector resolves)
LEAKY = {
    "transport": (raises(httpx.ConnectError(f"cannot reach the destination ({LEAK})")), CRED),
    "http_500": (respond(500, envelope("internal", f"failed ({LEAK})")), CRED),
    "http_500_text": (lambda request: httpx.Response(500, text=f"<html>{LEAK}</html>"), CRED),
    "declared_refusal": (respond(400, envelope("invalid_request", f"bad request ({LEAK})")), CRED),
    "credential_straddling_the_sanitizer_cap": (raises(httpx.ConnectError(_straddling_error())), LONG_CRED),
}


@pytest.mark.parametrize("name", list(LEAKY))
def test_connector_errors_sanitized(name: str, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    declared = contract()
    handler, credential = LEAKY[name]
    run = drive(handler, declared=declared, resolver=Resolver(credential))
    result = run.result

    assert result.kind is (KIND.NO_EFFECT_FAILURE if name == "declared_refusal" else KIND.UNCERTAIN)
    # The credential really travelled, so the redaction below is not true by default.
    assert run.wire.requests[0].headers["authorization"] == f"Bearer {credential}"

    assert result.error is not None and "[redacted]" in result.error
    shown = [
        result.error,
        repr(result),
        repr(run.connector),
        repr(declared),
        caplog.text,
        *[record.getMessage() for record in caplog.records],
    ]
    assert any(record.name.startswith("agentogami.adapters.http") for record in caplog.records)
    for planted in (BEARER, DSN_PW, credential):
        for text in shown:
            assert planted not in text, (name, planted)
    # Not a whole credential only: no piece of 6 or more characters of it survives either (a half copy).
    for start in range(len(credential) - 5):
        for text in shown:
            assert credential[start : start + 6] not in text, (name, start)


def test_connector_success_body_never_echoes_the_credential() -> None:
    run = drive(respond(200, {"echo": {"authorization": f"Bearer {CRED}"}, "ok": True}))
    result = run.result
    assert result.kind is KIND.SUCCESS
    assert result.body == {"echo": {"authorization": "Bearer [redacted]"}, "ok": True}
    assert CRED not in repr(result)


def test_sanitize_error_is_the_one_sanitizer_and_redacts_given_values() -> None:
    from agentogami.api import sanitize_error as exported
    assert exported is sanitize_error  # the client surface exports the one sanitizer

    assert sanitize_error(f"upstream rejected {CRED}", secrets=[CRED]) == "upstream rejected [redacted]"
    # A blank value in `secrets` redacts nothing (an empty needle would match between every character).
    assert sanitize_error("plain text", secrets=["", "   "]) == "plain text"
    # A longer value goes first, so a value that contains another is not left half-visible.
    assert sanitize_error("x ab-cd y", secrets=["ab", "ab-cd"]) == "x [redacted] y"

    # The leak the kit's test found in the moved patterns: the token after `Authorization: <scheme>` stayed.
    for header in (f"Authorization: Bearer {BEARER}", f"authorization=Bearer {BEARER}", f"Authorization: Basic {BEARER}"):
        assert BEARER not in sanitize_error(f"rejected ({header}) by upstream"), header
    assert sanitize_error("connection refused: server not listening on port 8080") == (
        "connection refused: server not listening on port 8080"
    )


def test_sanitizer_module_loads_without_httpx_or_pydantic() -> None:
    """`agentogami.api` exports the sanitizer, so the sanitizer module must stay light."""
    code = (
        "import sys, agentogami.adapters.http.sanitize\n"
        "print(sorted(m for m in ('httpx', 'pydantic') if m in sys.modules))\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"
