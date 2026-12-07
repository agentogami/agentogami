"""04.87 / design 8.3: fixed WooCommerce operations over the HTTP kit.

Provider fields are data. Credentials, destinations and customer identity never
come from tool arguments. The host keeps sealed-pair custody around this object.
"""
from agentogami.adapters.http.connector import HttpConnector, KeyPairAuth
from agentogami.adapters.http.web import checked_url
from agentogami.contracts import LookupFound, LookupIndeterminate, OutcomeKind, ToolOutcome


PRODUCT_FIELDS = "id,name,price,stock_status,permalink,images"
ORDER_FIELDS = "id,number,status,currency,total,date_created,customer_id,line_items"
CUSTOMER_FIELDS = "id,first_name,last_name,date_created,orders_count,total_spent"


def _text(value):
    # NET-NEW 2048-character field ceiling: bounded product cards, never full provider records.
    return value[:2048] if type(value) is str else ""


def _failure():
    return ToolOutcome.no_effect_failure(model_result={"error": "woocommerce_request_failed"})


def _not_found():
    # reference@bc909070 connector_repo.py:get_by_owner (61-69): all owner predicates,
    # and the same absence answer for a foreign or missing destination record.
    return ToolOutcome.no_effect_failure(model_result={"error": "not_found"})


def _owns(raw, customer_id):
    
    # backend/app/connectors/woocommerce.py:_owns, with changes: exact mapped ID
    # only; unsigned billing/widget email and guest-customer0 never authorize.
    return (type(customer_id) is int and customer_id > 0 and type(raw) is dict
        and type(raw.get("customer_id")) is int and raw["customer_id"] == customer_id)


def _order_view(raw):
    items = raw.get("line_items")
    return {"id": raw["id"], **{key: _text(raw.get(key)) for key in
        ("number", "status", "currency", "total", "date_created")},
        "items": [{"name": _text(item.get("name")),
            "quantity": item.get("quantity") if type(item.get("quantity")) is int else None,
            "total": _text(item.get("total"))} for item in (items[:100] if type(items) is list else [])
            if type(item) is dict]}  # NET-NEW100: projection ceiling inside the host's byte cap.


def _customer_view(raw):
    return {"id": raw["id"], **{key: _text(raw.get(key)) for key in
        ("first_name", "last_name", "date_created", "total_spent")},
        "orders_count": raw.get("orders_count") if type(raw.get("orders_count")) is int else None}


class WooCommerceConnector:
    def __init__(self, client, destination, *, secret, timeout_s, api_path="/wp-json/wc/v3", before_write=None):
        if destination.scheme != "https" or not isinstance(destination.auth, KeyPairAuth):
            raise ValueError("WooCommerce requires a fixed HTTPS key pair")
        if (not api_path.startswith("/") or api_path.startswith("//") or "?" in api_path
                or "#" in api_path or not api_path.endswith("/wp-json/wc/v3")
                or any(part in {".", ".."} for part in api_path.split("/")) or "%" in api_path):
            raise ValueError("WooCommerce requires one exact API path")
        checked_url(f"https://{destination.host}{api_path}")
        self._http = HttpConnector(client, destination, secret=secret, env="prod")
        self._path, self._timeout_s = api_path, timeout_s
        self._before_write = before_write

    async def _send(self, method, suffix, **kwargs):
        return await self._http.send(method, self._path + suffix, timeout_s=self._timeout_s, **kwargs)

    
    # backend/app/connectors/woocommerce.py:WooCommerceConnector.call_tool/_product,
    # with changes: strict projection, bounded fields, kit sanitization, no summary duplication.
    async def search_products(self, query):
        result = await self._send("GET", "/products", params={"search": query, "per_page": "5",
            "_fields": PRODUCT_FIELDS})
        if result.kind != OutcomeKind.SUCCESS or type(result.body) is not list:
            return _failure()
        products = []
        for raw in result.body[:5]:
            if type(raw) is not dict or type(raw.get("id")) is not int:
                return _failure()
            images = raw.get("images")
            first = images[0] if type(images) is list and images and type(images[0]) is dict else {}
            products.append({"id": raw["id"], **{key: _text(raw.get(key)) for key in
                ("name", "price", "stock_status", "permalink")}, "image": _text(first.get("src")) or None})
        return ToolOutcome.success(model_result={"products": products})

    async def my_orders(self, customer_id):
        result = await self._send("GET", "/orders", params={"customer": str(customer_id),
            "per_page": "5", "_fields": ORDER_FIELDS})
        if result.kind != OutcomeKind.SUCCESS or type(result.body) is not list:
            return _failure()
        return ToolOutcome.success(model_result={"orders": [_order_view(raw) for raw in result.body[:5]
            if _owns(raw, customer_id) and type(raw.get("id")) is int]})

    async def _owned_order(self, order_id, customer_id):
        result = await self._send("GET", f"/orders/{order_id}", params={"_fields": ORDER_FIELDS})
        if (result.kind == OutcomeKind.SUCCESS and _owns(result.body, customer_id)
                and type(result.body.get("id")) is int and result.body["id"] == order_id):
            return result.body
        return None

    async def get_order(self, order_id, customer_id):
        raw = await self._owned_order(order_id, customer_id)
        return _not_found() if raw is None else ToolOutcome.success(model_result=_order_view(raw))

    async def get_customer(self, customer_id):
        result = await self._send("GET", f"/customers/{customer_id}", params={"_fields": CUSTOMER_FIELDS})
        if (result.kind != OutcomeKind.SUCCESS or type(result.body) is not dict
                or type(result.body.get("id")) is not int or result.body["id"] != customer_id):
            return _not_found()
        return ToolOutcome.success(model_result=_customer_view(result.body))

    async def list_customers(self, page, per_page):
        result = await self._send("GET", "/customers", params={"page": str(page), "per_page": str(per_page),
            "orderby": "id", "_fields": CUSTOMER_FIELDS})
        if result.kind != OutcomeKind.SUCCESS or type(result.body) is not list:
            return _failure()
        return ToolOutcome.success(model_result={"customers": [_customer_view(raw) for raw in result.body[:per_page]
            if type(raw) is dict and type(raw.get("id")) is int]})

    async def lookup_status(self, order_id, status, customer_id):
        raw = await self._owned_order(order_id, customer_id)
        if raw is not None and raw.get("status") == status:
            return LookupFound(receipt={"order_id": order_id, "status": status})
        # A404/timeout/different status cannot prove the original PUT cannot
        # still take effect. Never manufacture LookupAbsent or trigger a resend.
        return LookupIndeterminate(reason="WooCommerce status read-back is inconclusive")

    async def update_order_status(self, order_id, status, customer_id):
        raw = await self._owned_order(order_id, customer_id)
        if raw is None:
            return _not_found()
        receipt = {"order_id": order_id, "status": status}
        if raw.get("status") == status:
            return ToolOutcome.success(receipt=receipt, model_result=receipt)
        if self._before_write is not None and not await self._before_write():
            return ToolOutcome.uncertain(model_result={"error": "woocommerce_outcome_unknown"})
        result = await self._send("PUT", f"/orders/{order_id}", json_body={"status": status})
        if (result.kind == OutcomeKind.SUCCESS and _owns(result.body, customer_id)
                and type(result.body.get("id")) is int and result.body["id"] == order_id
                and result.body.get("status") == status):
            return ToolOutcome.success(receipt=receipt, model_result=receipt)
        if not result.sent:
            return _failure()
        found = await self.lookup_status(order_id, status, customer_id)
        if isinstance(found, LookupFound):
            return ToolOutcome.success(receipt=found.receipt, model_result=dict(found.receipt))
        return ToolOutcome.uncertain(model_result={"error": "woocommerce_outcome_unknown"})
