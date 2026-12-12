"""The served agent's usage report: `GET /api/internal/usage` (decision 2 for the gateway secret; design section 8.1: this module only reads).

A live agent's model spend is recorded in its own container's database. The platform charges its owner for it by pulling this
report every 60 s (a billing host plugin's poller). This is the agent's side: a read-only list of the attempts it settled after a cursor.

- **Who may read it.** Only the platform: the request carries `X-Agentogami-Gateway` with this agent's gateway secret
  (`HMAC-SHA256(AGENTOGAMI_SECRET_DEVELOPER_GATEWAY, workspace_id)`), checked as its sha256 against the digest the deployer wrote
  (`DeveloperGateway.platform_secret_ok`, or a team agent's `WidgetGate.platform_secret_ok`; `hmac.compare_digest`). Nothing else
  counts: a session cookie, a staff token, a developer key (the proxy's `X-Agentogami-Key` without the secret), a team member's name
  or visitor token, or a forged or missing secret all get the same plain 404 a path that does not exist gets, and nothing is read. The
  route is mounted only where the agent mounts its delivery routes AND has the gateway: a customer agent the deployer configured, or a
  team (internal) agent's team chat, which runs on the platform's model keys as well; elsewhere (an internal agent without the
  team chat) it does not exist. The platform's public proxy never forwards it (its allowlist
  is `/v1/models`, `/v1/chat/completions`, `/v1/runs/<id>` and `/mcp`: `hosts/agent_gateway.py`).
- **What it says.** `{"attempts": [{attempt_id, model, role, purpose, tokens, cost_micro, currency, settled_at}], "next_cursor"}`:
  the reservations settled with a cost (`status = 'settled'`, `actual > 0`; a child's allocation receipt is not a model call and is
  left out, as the platform's own sweep leaves it out), ordered by when they settled (the `attempt.settled` event's `ts`) and then by
  attempt id. `tokens` is the settlement's own token buckets (`input` as the SDK counts it, cache reads and writes included, as
  `SettledAttempt.usage` holds it; `cache_read` and `cache_write` are `null` for an embedding), or `null` when the settlement recorded
  none (a priced tool). `cost_micro` is the attempt's actual cost in integer micro-units of `currency`. No run id, no text, no person.
- **The cursor** is `(settled_at, attempt_id)` of the last attempt returned, encoded (`v1.` + base64url). It is derived from the data
  alone, so it is the same before and after a restart of either side, and it only moves forward. An attempt is reported only once
  its settlement is `SETTLE_LAG_S` old: the event's `ts` is taken just before its unit commits, so a settlement still committing
  can never carry a `ts` below a cursor already handed out (it would be skipped for good). The platform charges each attempt with
  the key `agent:<workspace_id>:<attempt_id>`, so reading a page twice charges nothing twice.

Benchmark: none — no reference bills hosted agents; the platform-to-agent secret is 's (`hosts/developer_gateway.py`).
"""
from __future__ import annotations

import base64
import binascii
import logging
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import text

from agentogami.contracts import Scope

__all__ = ["MAX_LIMIT", "ROUTE", "SETTLE_LAG_S", "decode_cursor", "encode_cursor", "usage_report_router"]

logger = logging.getLogger(__name__)

ROUTE = "/api/internal/usage"
MAX_LIMIT = 500           # the spec's own bound (B5: `limit <= 500`)
SETTLE_LAG_S = 30.0       # NET-NEW: far above a settling unit's commit (milliseconds); the platform pulls every 60 s, so a charge lags at most ~90 s
_CURSOR_PREFIX = "v1."
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_CURSOR_CHARS = 512       # NET-NEW: an ISO time and an attempt id fit many times over; anything longer is not ours

# Constant SQL (the single-writer scan reads f-strings as opaque writes); a read only.
_PAGE = text(
    "SELECT r.attempt_id, r.model, r.role, r.purpose, r.currency, r.actual, e.ts AS settled_at, e.payload -> 'usage' AS usage "
    "FROM reservations r JOIN outbox_events e ON e.attempt_id = r.attempt_id AND e.type = 'attempt.settled' AND e.client_id = r.client_id "
    "WHERE r.client_id = :client AND r.status = 'settled' AND r.actual > 0 AND r.purpose <> 'child' "
    "AND e.ts <= :until AND (e.ts, r.attempt_id) > (:after_at, :after_id) "
    "ORDER BY e.ts, r.attempt_id LIMIT :limit")

# Analytics telemetry variant (`?include_free=1`): also includes $0 local Ollama and unpriced BYOK attempts that settled
# with real token or rerank unit counts (`settled_zero` failed attempts excluded).
_PAGE_WITH_FREE_TOKENS = text(
    "SELECT r.attempt_id, r.model, r.role, r.purpose, r.currency, r.actual, e.ts AS settled_at, e.payload -> 'usage' AS usage "
    "FROM reservations r JOIN outbox_events e ON e.attempt_id = r.attempt_id AND e.type = 'attempt.settled' AND e.client_id = r.client_id "
    "WHERE r.client_id = :client AND r.status = 'settled' AND r.purpose <> 'child' "
    "AND (r.actual > 0 OR ((e.payload -> 'usage') IS NOT NULL AND (e.payload ->> 'settled_zero') IS NULL)) "
    "AND e.ts <= :until AND (e.ts, r.attempt_id) > (:after_at, :after_id) "
    "ORDER BY e.ts, r.attempt_id LIMIT :limit")


class CursorRefused(ValueError):
    """A cursor this agent did not make."""


def encode_cursor(settled_at: datetime, attempt_id: str) -> str:
    raw = f"{settled_at.astimezone(timezone.utc).isoformat()}|{attempt_id}".encode("utf-8")
    return _CURSOR_PREFIX + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(cursor: str | None) -> tuple[datetime, str]:
    """(settled_at, attempt_id) of a cursor, or the start of time for none. `CursorRefused` for anything this module did not make."""
    if not cursor:
        return _EPOCH, ""
    if len(cursor) > _CURSOR_CHARS or not cursor.startswith(_CURSOR_PREFIX):
        raise CursorRefused("not a usage cursor")
    body = cursor[len(_CURSOR_PREFIX):]
    try:
        stamp, _, attempt_id = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode("utf-8").partition("|")
        when = datetime.fromisoformat(stamp)
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise CursorRefused("not a usage cursor") from None
    if when.tzinfo is None or not attempt_id:
        raise CursorRefused("not a usage cursor")
    return when, attempt_id


def _tokens(usage: Any) -> dict[str, int | None] | None:
    if not isinstance(usage, dict) or "input_tokens" not in usage or "output_tokens" not in usage:
        return None
    return {"input": usage["input_tokens"], "output": usage["output_tokens"], "cache_read": usage.get("cache_read_tokens"),
            "cache_write": usage.get("cache_write_tokens")}


def _not_found() -> JSONResponse:
    # Byte for byte the answer of a path that does not exist (FastAPI's own 404): nothing says the route is here.
    return JSONResponse({"detail": "Not Found"}, status_code=404)


def usage_report_router(kernel: Any, gateway: Any, *, now: Callable[[], datetime] | None = None) -> APIRouter:
    """The route (the module docstring). `gateway` is the agent's `DeveloperGateway`; `now` is a test's clock (wall time by default:
    the settlement's `ts` is wall time too, `kernel/events/outbox.py`)."""
    client_id: str = kernel.host.settings.client_id
    clock = now or (lambda: datetime.now(timezone.utc))
    router = APIRouter()

    @router.get(ROUTE, include_in_schema=False)
    async def usage(request: Request) -> Response:
        if not gateway.platform_secret_ok(request):
            return _not_found()
        try:
            after_at, after_id = decode_cursor(request.query_params.get("after"))
            raw_limit = request.query_params.get("limit")
            limit = MAX_LIMIT if raw_limit is None else int(raw_limit)
            if not 1 <= limit <= MAX_LIMIT:
                raise ValueError
        except (CursorRefused, ValueError):
            return JSONResponse({"error": {"code": "invalid_request", "message": f"after must be a cursor of this report and limit "
                                           f"1 to {MAX_LIMIT}."}}, status_code=400)
        include_free = request.query_params.get("include_free") == "1"
        until = clock() - timedelta(seconds=SETTLE_LAG_S)
        params = {"client": client_id, "until": until, "after_at": after_at, "after_id": after_id, "limit": limit}
        async with kernel.host.units(Scope.system(client_id)) as uow:
            if include_free:
                rows = (await uow.session.execute(_PAGE_WITH_FREE_TOKENS, params)).mappings().all()
            else:
                rows = (await uow.session.execute(_PAGE, params)).mappings().all()
        attempts = [{"attempt_id": row["attempt_id"], "model": row["model"], "role": row["role"], "purpose": row["purpose"],
                     "tokens": _tokens(row["usage"]), "cost_micro": row["actual"], "currency": row["currency"],
                     "settled_at": row["settled_at"].astimezone(timezone.utc).isoformat()} for row in rows]
        last = rows[-1] if rows else None
        next_cursor = (encode_cursor(last["settled_at"], last["attempt_id"]) if last is not None
                       else request.query_params.get("after") or None)
        return JSONResponse({"attempts": attempts, "next_cursor": next_cursor}, headers={"Cache-Control": "no-store"})

    return router
