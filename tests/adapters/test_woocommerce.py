"""T04.87: fixed Woo requests, bounded provider data and conservative recovery."""
import asyncio
from importlib import import_module, util
import json

import httpx
import pytest

from agentogami.adapters.http.connector import DestinationContract, KeyPairAuth
from agentogami.contracts import OutcomeKind, Secret, SecretRef


KEY = SecretRef(secret="woo/key")
PAIR = SecretRef(secret="woo/secret")
DESTINATION = DestinationContract(scheme="https", host="shop.example.com",
    auth=KeyPairAuth(key=KEY, secret=PAIR), idempotency_header=None)


def woo_module():
    assert util.find_spec("agentogami.adapters.woocommerce") is not None, "fixed WooCommerce backend is missing"
    return import_module("agentogami.adapters.woocommerce")


async def secret(ref):
    return Secret({KEY: "synthetic-woo-key", PAIR: "synthetic-woo-secret"}[ref])


def test_woocommerce_products_are_bounded_projected_and_sanitized():
    module = woo_module()
    seen = []
    def wire(request):
        seen.append(request)
        assert request.method == "GET" and request.url.path == "/wp-json/wc/v3/products"
        assert dict(request.url.params) == {"search": "tea", "per_page": "5",
            "_fields": "id,name,price,stock_status,permalink,images"}
        return httpx.Response(200, json=[{"id": i, "name": "tea synthetic-woo-secret", "price": "9",
            "stock_status": "instock", "permalink": "https://shop.example.com/tea", "private": "omit",
            "images": [{"src": "https://shop.example.com/image", "alt": "omit"}]} for i in range(9)])
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
            backend = module.WooCommerceConnector(client, DESTINATION, secret=secret, timeout_s=2.0)
            outcome = await backend.search_products("tea")
        assert outcome.kind == OutcomeKind.SUCCESS
        products = outcome.model_result["products"]
        assert len(products) == 5 and products[0]["image"] == "https://shop.example.com/image"
        assert set(products[0]) == {"id", "name", "price", "stock_status", "permalink", "image"}
        assert "synthetic-woo-secret" not in json.dumps(outcome.model_result)
        assert len(seen) == 1
    asyncio.run(scenario())


def test_woocommerce_my_orders_bound_to_verified_customer():
    module = woo_module()
    assert hasattr(module.WooCommerceConnector, "my_orders"), "WooCommerce verified-customer reads are missing"
    def wire(request):
        assert request.url.params["customer"] == "17"
        return httpx.Response(200, json=[{"id": 1, "customer_id": 17, "status": "processing"},
            {"id": 2, "customer_id": 99, "billing": {"email": "victim@example.com"}},
            {"id": 3, "customer_id": "17"}, {"id": 4, "customer_id": 0}])
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
            backend = module.WooCommerceConnector(client, DESTINATION, secret=secret, timeout_s=2.0)
            result = await backend.my_orders(17)
            assert [row["id"] for row in result.model_result["orders"]] == [1]
    asyncio.run(scenario())


@pytest.mark.parametrize("operation", ["get_order", "get_customer", "update_order_status"])
def test_woocommerce_foreign_record_is_not_found_even_for_approved_write(operation):
    module = woo_module()
    assert hasattr(module.WooCommerceConnector, operation), "WooCommerce owner-checked operation is missing"
    calls = []
    def wire(request):
        calls.append(request.method)
        return httpx.Response(200, json={"id": 99, "customer_id": 99, "status": "processing",
            "email": "victim@example.com", "billing": {"email": "victim@example.com"}})
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
            backend = module.WooCommerceConnector(client, DESTINATION, secret=secret, timeout_s=2.0)
            if operation == "get_customer":
                result = await backend.get_customer(17)
            elif operation == "get_order":
                result = await backend.get_order(4, 17)
            else:
                result = await backend.update_order_status(4, "cancelled", 17)
        assert result.kind == OutcomeKind.NO_EFFECT_FAILURE
        assert result.model_result == {"error": "not_found"}
        assert calls == ["GET"]
    asyncio.run(scenario())


@pytest.mark.parametrize("read_back", ["found", "unavailable", "different", "foreign"])
def test_update_order_status_fixture(read_back):
    module = woo_module()
    assert hasattr(module.WooCommerceConnector, "update_order_status"), "WooCommerce lost-response read-back is missing"
    calls, writes = [], []
    def wire(request):
        calls.append((request.method, request.url.path))
        assert request.url.path == "/wp-json/wc/v3/orders/4"
        if request.method == "PUT":
            writes.append(json.loads(request.content))
            raise httpx.ReadError("lost synthetic-woo-secret", request=request)
        if not writes:
            return httpx.Response(200, json={"id": 4, "customer_id": 17, "status": "processing"})
        if read_back == "unavailable":
            return httpx.Response(503, text="synthetic-woo-secret")
        return httpx.Response(200, json={"id": 4, "customer_id": 99 if read_back == "foreign" else 17,
            "status": "processing" if read_back == "different" else "cancelled"})
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
            backend = module.WooCommerceConnector(client, DESTINATION, secret=secret, timeout_s=2.0)
            result = await backend.update_order_status(4, "cancelled", 17)
        assert result.kind == (OutcomeKind.SUCCESS if read_back == "found" else OutcomeKind.UNCERTAIN)
        assert result.receipt == ({"order_id": 4, "status": "cancelled"} if read_back == "found" else None)
        assert writes == [{"status": "cancelled"}] and [m for m, _ in calls] == ["GET", "PUT", "GET"]
        assert "synthetic-woo-secret" not in json.dumps(result.model_result)
    asyncio.run(scenario())


@pytest.mark.parametrize("attack", ["private_dns", "redirect", "oversized"])
def test_woocommerce_uses_guarded_numeric_transport_and_response_bounds(monkeypatch, attack):
    from test_web_fetch import Network, resolver, response
    from agentogami.adapters.http.web import create_web_client
    module = woo_module()
    resolver(monkeypatch, [["127.0.0.1"]] if attack == "private_dns" else [["93.184.216.34"]])
    raw = (response(status=302, headers=b"Location: http://10.0.0.1/private\r\n")
        if attack == "redirect" else response(b"[" + b" " * 500 + b"]", headers=b"Content-Type: application/json\r\n"))
    network = Network(raw)
    async def scenario():
        async with create_web_client(network_backend=network, max_response_bytes=100) as client:
            backend = module.WooCommerceConnector(client, DESTINATION, secret=secret, timeout_s=2.0)
            outcome = await backend.search_products("tea")
            assert outcome.kind == OutcomeKind.NO_EFFECT_FAILURE
    asyncio.run(scenario())
    assert network.connected == ([] if attack == "private_dns" else [("93.184.216.34", 443)])
    assert len(network.responses) == (1 if attack == "private_dns" else 0)
    assert all(stream.closed for stream in network.streams)
