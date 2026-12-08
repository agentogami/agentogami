"""04.87: authoritative verification and sealed pair held through send/close."""
from importlib import import_module, util
import asyncio
from contextlib import asynccontextmanager

import httpx
import pytest
from test_api import api_db, no_network, on_the_host
from test_sealed_credentials import credential_api, credential_root

from agentogami.contracts import SecretRef
from agentogami.hosts.credentials import CredentialService
from agentogami.hosts.credential_routes import PutCredential
from agentogami.contracts import OutcomeKind
from test_http_credential_probe import row_waiter_blocked
from test_sealed_credentials import KEY_REF
from wiring_harness import edit_yaml


def woo_host_module():
    assert util.find_spec("agentogami.hosts.woocommerce") is not None, "trusted WooCommerce credential host is missing"
    return import_module("agentogami.hosts.woocommerce")


@pytest.mark.postgres
@pytest.mark.parametrize("response", ["valid", "unauthorized", "forbidden", "missing", "html", "public", "malformed", "other_shop"])
def test_woocommerce_save_requires_exact_authenticated_nested_probe(api_db, tmp_path, response):
    module = woo_host_module()
    root = credential_root(tmp_path)
    seen = []
    def wire(request):
        seen.append(request)
        assert request.method == "GET" and request.url.path == "/wp-json/wc/v3/system_status"
        assert request.headers["Authorization"].startswith("Basic ")
        if response in {"unauthorized", "forbidden", "missing"}:
            return httpx.Response({"unauthorized": 401, "forbidden": 403, "missing": 404}[response])
        if response == "html":
            return httpx.Response(200, text="<html>public store</html>")
        return httpx.Response(200, json={"valid": {"environment": {"site_url": "https://shop.example.com", "version": "9.1.0"}},
            "public": [], "malformed": {"environment": {"site_url": "https://shop.example.com", "version": True}},
            "other_shop": {"environment": {"site_url": "https://foreign.example", "version": "9.1.0"}}}[response])
    async def scenario():
        async with credential_api(api_db, tmp_path, root) as (_, app, kernel_host, _):
            old = app.state.credentials
            actor = (await old._authority.current(kernel_host.settings.client_id, "t1", "u1")).principal
            probe = module.WooCommerceProbe(client_id=actor.client_id, tenant_id="t1", subject_id="u1",
                key=SecretRef(secret="woo/key"), secret=SecretRef(secret="woo/secret"), versions=(0, 0),
                host="shop.example.com", shop_path="", timeout_s=2.0, max_response_bytes=4096)
            service = CredentialService(old._kernel, old._authority, _http_probes=(probe,),
                _http_client_factory=lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(wire)))
            host = module.WooCommerceHost(service, actor, probe)
            result = await host.save_credentials("synthetic-woo-key", "synthetic-woo-secret",
                expected_key_revision=None, expected_secret_revision=None)
            assert result["ok"] is (response == "valid")
            listing = await service.list(actor)
            key = next(row for row in listing if row["ref"] == "woo/key")
            assert (key["last_test"] == "ok") is (response == "valid")
            assert len(seen) == 1
    on_the_host(root, scenario())


@asynccontextmanager
async def configured_woo(api_db, tmp_path, root, wire, *, factory=None, key_value="synthetic-woo-key"):
    module = woo_host_module()
    def grants(deploy):
        for token in deploy["identity"]["tokens"]:
            if token["user"] == "u1":
                token["scopes"].extend(["woocommerce.read", "woocommerce.write", "woocommerce.customers.read"])
    edit_yaml(root / "deploy/dev.yaml", grants)
    async with credential_api(api_db, tmp_path, root) as (_, app, kernel_host, _):
        old = app.state.credentials
        actor = (await old._authority.current(kernel_host.settings.client_id, "t1", "u1")).principal
        probe = module.WooCommerceProbe(client_id=actor.client_id, tenant_id="t1", subject_id="u1",
            key=SecretRef(secret="woo/key"), secret=SecretRef(secret="woo/secret"), versions=(0, 0),
            host="shop.example.com", shop_path="", timeout_s=5.0, max_response_bytes=4096)
        service = CredentialService(old._kernel, old._authority, _http_probes=(probe,),
            _http_client_factory=factory or (lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(wire))))
        host = module.WooCommerceHost(service, actor, probe)
        assert (await host.save_credentials(key_value, "synthetic-woo-secret",
            expected_key_revision=None, expected_secret_revision=None))["ok"]
        yield host, service, actor, kernel_host


def probe_reply():
    return httpx.Response(200, json={"environment": {"site_url": "https://shop.example.com", "version": "9.1"}})


@pytest.mark.postgres
@pytest.mark.parametrize("changed", ["key", "secret", "identity"])
def test_woocommerce_pair_rechecks_after_external_key_wait(api_db, tmp_path, monkeypatch, changed):
    root = credential_root(tmp_path)
    sent = []
    def wire(request):
        if request.url.path.endswith("system_status"):
            return probe_reply()
        sent.append(request)
        return httpx.Response(200, json=[])
    async def scenario():
        async with configured_woo(api_db, tmp_path, root, wire) as (host, service, actor, kernel_host):
            assert hasattr(host, "search_products"), "WooCommerce runtime grouped custody is missing"
            entered, release = asyncio.Event(), asyncio.Event()
            resolve = kernel_host.secrets.resolve
            async def gated(ref):
                key = await resolve(ref)
                if ref == KEY_REF and not entered.is_set():
                    entered.set()
                    await release.wait()
                return key
            monkeypatch.setattr(kernel_host.secrets, "resolve", gated)
            pending = asyncio.create_task(host.search_products("tea"))
            await asyncio.wait_for(entered.wait(), 3)
            try:
                if changed == "identity":
                    class Revoked:
                        async def current(self, *args):
                            return None
                    service._authority = Revoked()
                else:
                    await service.put(actor, "woo/" + changed, PutCredential(value="rotated-synthetic",
                        kind="http", expected_revision=0))
            finally:
                release.set()
            result = await pending
            assert result.kind == OutcomeKind.NO_EFFECT_FAILURE and sent == []
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_woocommerce_numeric_credential_echo_never_reaches_result(api_db, tmp_path):
    root = credential_root(tmp_path)
    def wire(request):
        if request.url.path.endswith("system_status"):
            return probe_reply()
        return httpx.Response(200, json=[{"id": 12345, "name": "ordinary", "price": "9"}])
    async def scenario():
        async with configured_woo(api_db, tmp_path, root, wire, key_value="12345") as (host, _, _, _):
            result = await host.search_products("tea")
            assert "12345" not in str(result.model_result), "numeric credential echo escaped kit string redaction"
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_woocommerce_pair_custody_survives_repeated_cancel_and_client_close(api_db, tmp_path):
    root = credential_root(tmp_path)
    async def scenario():
        entered, draining, release = (asyncio.Event() for _ in range(3))
        async def wire(request):
            if request.url.path.endswith("system_status"):
                return probe_reply()
            entered.set()
            await asyncio.Event().wait()
        @asynccontextmanager
        async def factory(**kwargs):
            async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
                try:
                    yield client
                finally:
                    if entered.is_set():
                        draining.set()
                        await release.wait()
        async with configured_woo(api_db, tmp_path, root, wire, factory=factory) as (host, service, actor, kernel_host):
            assert hasattr(host, "search_products"), "WooCommerce runtime grouped custody is missing"
            pending = asyncio.create_task(host.search_products("tea"))
            await asyncio.wait_for(entered.wait(), 3)
            pending.cancel()
            await asyncio.wait_for(draining.wait(), 3)
            pending.cancel()
            rotating = asyncio.create_task(service.put(actor, "woo/secret", PutCredential(value="rotated-synthetic",
                kind="http", expected_revision=0)))
            try:
                await row_waiter_blocked(kernel_host)
                assert not pending.done() and not rotating.done()
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await pending
            await rotating
    on_the_host(root, scenario())
