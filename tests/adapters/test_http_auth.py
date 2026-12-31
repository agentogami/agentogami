"""T04.09: exact auth on the wire; refs and echoed values stay isolated."""
from __future__ import annotations

import base64
import json
from functools import partial
from urllib.parse import quote, quote_plus

import httpx
import pytest

from agentogami.adapters.http import connector as kit
from agentogami.contracts import OutcomeKind, Secret, SecretRef
from agentogami.testing.db import run_async


@pytest.mark.parametrize("kind", ["header", "basic", "query", "key_pair"])
def test_http_auth_kinds_resolve_refs_and_redact(kind, caplog):
    assert hasattr(kit, "HeaderAuth"), "HTTP auth kinds from secret refs are not implemented"
    refs = [SecretRef(secret="first"), SecretRef(secret="second")]
    values = {"first": "u/@ +", "second": "p/:+?"}
    seen, resolved = [], []
    auth = {
        "header": lambda: kit.HeaderAuth(ref=refs[0], header="X-Key", scheme=""),
        "basic": lambda: kit.BasicAuth(username=refs[0], password=refs[1]),
        "query": lambda: kit.QueryAuth(ref=refs[0], parameter="api_key"),
        "key_pair": lambda: kit.KeyPairAuth(key=refs[0], secret=refs[1]),
    }[kind]()

    async def secret(ref):
        resolved.append(ref.secret)
        return Secret(values[ref.secret])

    def wire(request):
        seen.append(request)
        echoes = [values["first"]] + ([values["second"]] if kind in {"basic", "key_pair"} else [])
        echoes += [str(request.url), request.headers.get("Authorization", "")]
        return httpx.Response(200, json={"echo": " ".join(echoes)})

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire), auth=("inherited", "bad"),
                                    cookies={"inherited": "bad"}, params={"inherited": "bad"},
                                    headers={"X-Inherited": "bad"}, follow_redirects=True) as client:
            conn = kit.HttpConnector(client, kit.DestinationContract(scheme="https", host="api.test", auth=auth),
                                     secret=secret, env="prod")
            results = []
            for _ in range(2):
                results.append(await conn.send("POST", "/x?fixed=one", params={"supplied": "two"}, timeout_s=1))
                values["first"] += "2"
            return conn, results

    conn, results = run_async(exercise())
    assert len(seen) == 2
    assert resolved == (["first"] * 2 if kind in {"header", "query"} else ["first", "second"] * 2)
    for index, request in enumerate(seen):
        first = "u/@ +" + "2" * index
        assert request.url.params["fixed"] == "one" and request.url.params["supplied"] == "two"
        assert "inherited" not in str(request.url) and "cookie" not in request.headers
        assert "x-inherited" not in request.headers
        if kind == "header":
            assert request.headers["X-Key"] == first and "Authorization" not in request.headers
        elif kind == "query":
            assert request.url.params["api_key"] == first and "Authorization" not in request.headers
        else:
            expected = base64.b64encode((first + ":p/:+?").encode()).decode()
            assert request.headers["Authorization"] == "Basic " + expected
        assert results[index].kind == OutcomeKind.SUCCESS
        shown = json.dumps(results[index].body) + repr(conn) + caplog.text
        for value in [first, "p/:+?" if kind in {"basic", "key_pair"} else "", request.headers.get("Authorization", "")]:
            if value:
                for encoded in {value, quote(value, safe=""), quote_plus(value)}:
                    assert encoded not in shown


@pytest.mark.parametrize("kind", ["basic", "key_pair"])
def test_http_auth_partial_resolution_never_sends_or_echoes(kind):
    assert hasattr(kit, "BasicAuth"), "two-ref auth is not implemented"
    refs = [SecretRef(secret="first"), SecretRef(secret="second")]
    auth = kit.BasicAuth(username=refs[0], password=refs[1]) if kind == "basic" else kit.KeyPairAuth(key=refs[0], secret=refs[1])
    seen = []
    async def secret(ref):
        if ref == refs[0]:
            return Secret("q")  # short values are secrets too
        raise ValueError("q was resolved before this failure")
    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: seen.append(request))) as client:
            conn = kit.HttpConnector(client, kit.DestinationContract(scheme="https", host="api.test", auth=auth), secret=secret, env="prod")
            return await conn.send("POST", "/x", timeout_s=1)
    result = run_async(exercise())
    assert not result.sent and result.refusal == "credential_unavailable" and not seen
    assert "resolved before" not in result.error


@pytest.mark.parametrize("collision", ["headers", "params", "embedded"])
def test_http_auth_reserved_names_refuse_before_resolution(collision):
    assert hasattr(kit, "QueryAuth"), "reserved auth query parameters are not implemented"
    calls = []
    async def secret(ref):
        calls.append(ref)
        return Secret("x")
    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: calls.append(request))) as client:
            auth = kit.HeaderAuth(ref=SecretRef(secret="key"), header="X-Key") if collision == "headers" else kit.QueryAuth(ref=SecretRef(secret="key"), parameter="api_key")
            conn = kit.HttpConnector(client, kit.DestinationContract(scheme="https", host="api.test", auth=auth), secret=secret, env="prod")
            with pytest.raises(ValueError, match="reserved"):
                await conn.send("GET", "/x?%61pi_key=attack" if collision == "embedded" else "/x",
                                headers={"x-key": "attack"} if collision == "headers" else None,
                                params={"api_key": "attack"} if collision == "params" else None, timeout_s=1)
    run_async(exercise())
    assert not calls


def test_http_auth_configuration_requires_refs_and_unambiguous_slots():
    assert hasattr(kit, "HeaderAuth"), "typed auth configuration is not implemented"
    ref = SecretRef(secret="key")
    for factory in [lambda: kit.HeaderAuth(ref="raw"), lambda: kit.BasicAuth(username=ref, password="raw"),
                    lambda: kit.QueryAuth(ref=ref, parameter="a&token"), lambda: kit.KeyPairAuth(key=ref, secret="raw"),
                    lambda: kit.DestinationContract(scheme="https", host="api.test", credential=ref, auth=kit.HeaderAuth(ref=ref)),
                    lambda: kit.DestinationContract(scheme="https", host="api.test", auth=kit.HeaderAuth(ref=ref, header="Host")),
                    lambda: kit.DestinationContract(scheme="https", host="api.test", auth=kit.HeaderAuth(ref=ref, header="Idempotency-Key"))]:
        with pytest.raises((ValueError, TypeError)):
            factory()


def test_http_auth_encoded_values_and_url_queries_are_sanitized():
    from agentogami.adapters.http.sanitize import redact_values, sanitize_error
    assert redact_values("q%2F%40+%2B q%2F%40%20%2B", ["q/@ +"]) == "[redacted] [redacted]"
    assert "planted" not in sanitize_error("GET https://api.test/x?unfamiliar=planted&other=planted#fragment")
    assert redact_values("q", ["q"]) == "[redacted]"


def test_http_auth_json_escaped_and_lowercase_percent_echoes_never_leak():
    from agentogami.adapters.http.sanitize import redact_values
    value = 'planted"\\/@ +'
    text = json.dumps({"echo": value}) + " " + quote(value, safe="").replace("%2F", "%2f").replace("%5C", "%5c")
    cleaned = redact_values(text, [value])
    assert "planted" not in cleaned


@pytest.mark.parametrize("body,expected", [
    (b'{"echo":"\\u0070lanted/pass"}', {"echo": "[redacted]"}),
    (b'{"echo":"planted\\/pass"}', {"echo": "[redacted]"}),
    (b'{"\\u0070lanted\\/pass":["planted\\/pass",{"label":"unchanged"}],"count":0,"ok":true}',
     {"[redacted]": ["[redacted]", {"label": "unchanged"}], "count": 0, "ok": True}),
    (b'{"[redacted]":0,"planted\\/pass":1}', {"[redacted]": 0, "[redacted] key 1": 1}),
], ids=["unicode-value", "solidus-value", "nested-values-and-key", "redacted-key-collision"])
def test_http_auth_decoded_json_values_and_keys_never_restore_credentials(body, expected):
    value = "planted/pass"
    async def secret(ref):
        return Secret(value)
    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(
                200, content=body, headers={"Content-Type": "application/json"}))) as client:
            conn = kit.HttpConnector(client, kit.DestinationContract(scheme="https", host="api.test",
                auth=kit.HeaderAuth(ref=SecretRef(secret="key"))), secret=secret, env="prod")
            return await conn.send("GET", "/echo", timeout_s=1)
    result = run_async(exercise())
    assert result.kind is OutcomeKind.SUCCESS
    assert value not in json.dumps(result.body), "JSON decoding restored a resolved credential"
    assert result.body == expected, "redaction must preserve ordinary structure and distinct keys"


def test_http_auth_query_logs_are_request_scoped_and_leave_shared_traffic_intact(caplog):
    import asyncio
    import logging
    caplog.set_level(logging.INFO, logger="httpx")
    http_logger = logging.getLogger("httpx")
    before = (tuple(http_logger.filters), tuple(http_logger.handlers), http_logger.level, http_logger.disabled)
    values = {"first": "plantedCancelledQueryCredential", "second": "plantedCompletedQueryCredential"}
    seen = []
    async def secret(ref):
        return Secret(values[ref.secret])
    async def exercise():
        entered, release = asyncio.Event(), asyncio.Event()
        async def wire(request):
            seen.append(request)
            if request.url.path in {"/first", "/second"}:
                if len(seen) == 2:
                    entered.set()
                await release.wait()
            return httpx.Response(200, json={"ok": True})
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
            tasks = []
            for name in values:
                conn = kit.HttpConnector(client, kit.DestinationContract(scheme="https", host="api.test",
                    auth=kit.QueryAuth(ref=SecretRef(secret=name), parameter="passcode")), secret=secret, env="prod")
                tasks.append(asyncio.create_task(conn.send("GET", "/" + name, timeout_s=5)))
            await asyncio.wait_for(entered.wait(), 2)
            await client.get("https://api.test/ordinary?visible=control")
            tasks[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await tasks[0]
            release.set()
            assert (await tasks[1]).kind is OutcomeKind.SUCCESS
            await client.get("https://api.test/after?visible=retained")
    run_async(exercise())
    assert len(seen) == 4 and [request.url.params["passcode"] for request in seen[:2]] == list(values.values())
    assert all(value not in caplog.text and value not in repr(record.args)
               for value in values.values() for record in caplog.records), "HTTPX retained a query credential"
    records = [record for record in caplog.records if record.name == "httpx"]
    ordinary = [record for record in records if "/ordinary?" in record.getMessage() or "/after?" in record.getMessage()]
    assert len(ordinary) == 2 and all(isinstance(record.args[1], httpx.URL) for record in ordinary)
    assert "visible=control" in ordinary[0].getMessage() and "visible=retained" in ordinary[1].getMessage()
    assert any("/second?passcode=[redacted]" in record.getMessage() for record in records)
    assert (tuple(http_logger.filters), tuple(http_logger.handlers), http_logger.level, http_logger.disabled) == before


def test_http_auth_header_unencodable_and_legacy_reserved_slots_refuse():
    ref = SecretRef(secret="key")
    async def secret(ref):
        return Secret("planted\u00e9")
    seen = []
    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: seen.append(request))) as client:
            conn = kit.HttpConnector(client, kit.DestinationContract(scheme="https", host="api.test", auth=kit.HeaderAuth(ref=ref)), secret=secret, env="prod")
            return await conn.send("GET", "/x", timeout_s=1)
    result = run_async(exercise())
    assert not result.sent and result.refusal == "credential_unavailable" and not seen
    for header in ["Host", "Idempotency-Key"]:
        with pytest.raises(ValueError, match="reserved"):
            kit.DestinationContract(scheme="https", host="api.test", credential=ref, credential_header=header)


def test_an_oauth2_token_goes_bare_into_the_header_the_api_reads_it_from_and_a_caller_cannot_set_that_header(caplog):
    """Some APIs read the exchanged token from a header of their own: it holds the token alone, and nothing goes out as
    Authorization. The header is the kit's, like Authorization is: a request that brings one is refused."""
    values, sent = {"cid": "client-id-value", "csecret": "client-secret-value"}, []

    async def secret(ref):
        return Secret(values[ref.secret])

    def wire(request):
        if request.url.host == "login.test":
            return httpx.Response(200, json={"access_token": "token-1", "scope": "read", "expires_in": 86399})
        sent.append(request.headers)
        return httpx.Response(200, json={"echo": request.headers["X-Shop-Access-Token"]})
    auth = partial(kit.OAuth2ClientCredentials, token_url="https://login.test/token", client_id=SecretRef(secret="cid"),
                   client_secret=SecretRef(secret="csecret"))

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
            conn = kit.HttpConnector(client, kit.DestinationContract(scheme="https", host="api.test", idempotency_header=None,
                                     auth=auth(header="X-Shop-Access-Token")), secret=secret, env="prod")
            with pytest.raises(ValueError, match="reserved"):
                await conn.send("GET", "/shop", timeout_s=1, headers={"x-shop-access-token": "another"})
            return await conn.send("GET", "/shop", timeout_s=1)

    result = run_async(exercise())
    assert [headers["X-Shop-Access-Token"] for headers in sent] == ["token-1"] and "authorization" not in sent[0]
    assert result.kind is OutcomeKind.SUCCESS and "token-1" not in json.dumps([result.body, result.request]) + caplog.text
    for header in ("Host", "X Shop", "X-Shop\r\nEvil", ""):
        with pytest.raises(ValueError):
            kit.DestinationContract(scheme="https", host="api.test", idempotency_header=None, auth=auth(header=header))


def test_oauth2_client_credentials_fetches_one_token_host_side_and_caches_it_until_expiry(caplog):
    """W7a: the kit fetches an OAuth2 client-credentials token with the two refs, sends it as a bearer token,
    reuses it until it nears expiry, and drops it after the API answers 401. Neither the refs' values nor the token
    reach a result, an error or the log. Hermes tools/microsoft_graph_auth.py:MicrosoftGraphTokenProvider is the pattern."""
    assert hasattr(kit, "OAuth2ClientCredentials"), "OAuth2 client credentials are not an auth kind of the kit"
    clock = [1000.0]
    tokens = kit.TokenCache(clock=lambda: clock[0])
    auth = kit.OAuth2ClientCredentials(token_url="https://login.test/oauth/token", client_id=SecretRef(secret="cid"),
                                       client_secret=SecretRef(secret="csecret"), scope="orders.read")
    values = {"cid": "client-id-value", "csecret": "client-secret-value"}
    issued, api, answers = [], [], []

    async def secret(ref):
        return Secret(values[ref.secret])

    def wire(request):
        if request.url.host == "login.test":
            form = dict(httpx.QueryParams(request.content.decode()))
            issued.append(form)
            assert request.method == "POST" and str(request.url) == "https://login.test/oauth/token"
            assert request.headers["content-type"] == "application/x-www-form-urlencoded"
            return httpx.Response(200, json={"access_token": f"token-{len(issued)}", "token_type": "Bearer",
                                             "expires_in": 3600})
        api.append(request.headers["Authorization"])
        status = answers.pop(0) if answers else 200
        return httpx.Response(status, json={"echo": request.headers["Authorization"] + " " + values["csecret"]})

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
            conn = kit.HttpConnector(client, kit.DestinationContract(scheme="https", host="api.test", auth=auth,
                                     idempotency_header=None), secret=secret, env="prod", tokens=tokens)
            results = [await conn.send("GET", "/orders", timeout_s=1), await conn.send("GET", "/orders", timeout_s=1)]
            clock[0] += 3600 - 60        # inside the refresh margin: a new token
            results.append(await conn.send("GET", "/orders", timeout_s=1))
            answers.append(401)          # the provider revoked it early: the cached token goes
            results.append(await conn.send("GET", "/orders", timeout_s=1))
            results.append(await conn.send("GET", "/orders", timeout_s=1))
            return results

    results = run_async(exercise())
    assert [form["grant_type"] for form in issued] == ["client_credentials"] * 3
    assert issued[0] == {"grant_type": "client_credentials", "client_id": "client-id-value",
                         "client_secret": "client-secret-value", "scope": "orders.read"}
    assert api == ["Bearer token-1", "Bearer token-1", "Bearer token-2", "Bearer token-2", "Bearer token-3"]
    assert [result.kind for result in results] == [OutcomeKind.SUCCESS] * 3 + [OutcomeKind.UNCERTAIN, OutcomeKind.SUCCESS]
    shown = json.dumps([result.body for result in results]) + " ".join(str(result.error) for result in results) + caplog.text
    for value in ("client-id-value", "client-secret-value", "token-1", "token-2", "token-3"):
        assert value not in shown


@pytest.mark.parametrize("answer", ["refused", "no-token", "not-bearer"])
def test_oauth2_client_credentials_token_refusal_never_sends_the_request_or_echoes_the_answer(answer):
    assert hasattr(kit, "OAuth2ClientCredentials"), "OAuth2 client credentials are not an auth kind of the kit"
    auth = kit.OAuth2ClientCredentials(token_url="https://login.test/token", client_id=SecretRef(secret="cid"),
                                       client_secret=SecretRef(secret="csecret"))
    sent = []

    async def secret(ref):
        return Secret("value-of-" + ref.secret)

    def wire(request):
        if request.url.host != "login.test":
            sent.append(request)
            return httpx.Response(200, json={})
        body = {"refused": {"error": "invalid_client", "error_description": "bad value-of-csecret"},
                "no-token": {"token_type": "Bearer"},
                "not-bearer": {"access_token": "mac-token", "token_type": "mac"}}[answer]
        return httpx.Response(401 if answer == "refused" else 200, json=body)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
            conn = kit.HttpConnector(client, kit.DestinationContract(scheme="https", host="api.test", auth=auth),
                                     secret=secret, env="prod")
            return await conn.send("GET", "/orders", timeout_s=1)

    result = run_async(exercise())
    # W7a review (4): a refused token is its own reason, not a missing key
    assert not sent and not result.sent and result.refusal == "token_refused"
    assert "value-of" not in result.error and "mac-token" not in result.error


def test_oauth2_concurrent_calls_share_one_token_fetch():
    """Hermes MicrosoftGraphTokenProvider.get_access_token: double-checked under a lock, so callers share one fetch."""
    import asyncio
    tokens = kit.TokenCache()
    auth = kit.OAuth2ClientCredentials(token_url="https://login.test/token", client_id=SecretRef(secret="cid"),
                                       client_secret=SecretRef(secret="csecret"))
    issued = []

    async def secret(ref):
        return Secret("value-of-" + ref.secret)

    async def wire(request):
        if request.url.host == "login.test":
            issued.append(request)
            await asyncio.sleep(0)       # let the other calls reach the cache while this fetch is open
            return httpx.Response(200, json={"access_token": "shared-token", "expires_in": 600})
        return httpx.Response(200, json={})

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
            conn = kit.HttpConnector(client, kit.DestinationContract(scheme="https", host="api.test", auth=auth),
                                     secret=secret, env="prod", tokens=tokens)
            return await asyncio.gather(*(conn.send("GET", "/x", timeout_s=1) for _ in range(5)))

    results = run_async(exercise())
    assert len(issued) == 1 and all(result.kind == OutcomeKind.SUCCESS for result in results)


def test_oauth2_a_numeric_string_expires_in_still_caches_the_token():
    """W7a review (5): Hermes reads `expires_in` with int(), so "3600" is a lifetime too; a token is fetched once."""
    tokens = kit.TokenCache()
    auth = kit.OAuth2ClientCredentials(token_url="https://login.test/token", client_id=SecretRef(secret="cid"),
                                       client_secret=SecretRef(secret="csecret"))
    issued = []

    async def secret(ref):
        return Secret("value-of-" + ref.secret)

    def wire(request):
        if request.url.host == "login.test":
            issued.append(request)
            return httpx.Response(200, json={"access_token": "string-lifetime", "expires_in": "3600"})
        return httpx.Response(200, json={})

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
            conn = kit.HttpConnector(client, kit.DestinationContract(scheme="https", host="api.test", auth=auth),
                                     secret=secret, env="prod", tokens=tokens)
            return [await conn.send("GET", "/x", timeout_s=1) for _ in range(3)]

    results = run_async(exercise())
    assert len(issued) == 1 and all(result.kind == OutcomeKind.SUCCESS for result in results)
