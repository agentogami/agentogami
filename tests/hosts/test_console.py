"""The appliance console's reads (`hosts/console.py`; Docker feature step 5, the design doc's build plan row 5: "Each
overview number equals a SQL recount over a seeded set of runs; a widget visitor or an API key gets 404").

A set of runs, calls, events, tool calls, writes, approvals, ratings and budget rows is planted with SQL at fixed times
around `NOW`, with values chosen so each number the console gives has one right answer, worked out here by hand from the
plant. Around it: another tenant's rows (never counted), rows outside the window, a held call, a child allowance that
settles at zero, a retry, a backup call, a call in another currency, an event payload with text that must never show,
and a call that crosses the owner's local midnight.
"""

from __future__ import annotations

import asyncio
import base64
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import insert
from test_api import api_db  # noqa: F401

from agentogami.capabilities.quality.tables import feedback
from agentogami.contracts import PolicySpec, Scope
from agentogami.hosts import console, owner_access
from agentogami.hosts.console import (EVENT_FIELDS, console_router, decode_cursor, encode_cursor, price_table,
                                    read_overview, read_run, read_tools, read_usage, usage_csv)
from agentogami.hosts.owner_access import OwnerAccess, owner_router
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.testing.db import PgSchema, run_async

postgres = pytest.mark.postgres
NOW = datetime(2026, 10, 26, 12, 0, tzinfo=timezone.utc)
CLIENT, TENANT, OTHER = "c1", "c1", "t2"
SCOPE = Scope(client_id=CLIENT, tenant_id=TENANT)
SECRET_TEXT = "the customer's card number is 4111 1111 1111 1111"


def ago(**delta) -> datetime:
    return NOW - timedelta(**delta)


def handles(session_id):
    return None if session_id is None or not session_id.startswith(("widget:", "oai-")) else f"cv_{session_id[-4:]}"


@dataclass
class Plant:
    rows: list

    def add(self, table, **values):
        self.rows.append((table, values))


def run(plant, session_id, status, at, *, run_id=None, root=None, tenant=TENANT):
    run_id = run_id or "run_" + uuid4().hex[:12]
    plant.add(tables.runs, client_id=CLIENT, tenant_id=tenant, run_id=run_id, session_id=session_id,
              root_run_id=root or run_id, parent_run_id=root, status=status,
              limit_reason="budget" if status == "limit_reached" else None, spec_hash="spec", core_release="0.2.0",
              principal={"kind": "user"}, scope={}, deadline=at + timedelta(hours=1), policy_revision=1,
              input="hello", result=None, active_time_s=1.0, cancel_requested=False, generation=1, revision=1,
              resume_requested=False, policy_denials=0, created_at=at)
    return run_id


def call(plant, run_id, root, at, *, purpose="main", role="main", model="claude-x", actual=1_000, held=False,
         usage=None, ms=500, currency="USD", tenant=TENANT, timing=None):
    attempt = "att_" + uuid4().hex[:12]
    plant.add(tables.reservations, client_id=CLIENT, tenant_id=tenant, attempt_id=attempt, run_id=run_id,
              root_run_id=root, segment_id="seg", generation=1, purpose=purpose, role=role, model=model,
              currency=currency, bound=actual * 10, held=actual * 10 if held else 0, actual=None if held else actual,
              scopes=[], status="held" if held else "settled", created_at=at)
    if not held:
        event(plant, run_id, root, "attempt.settled", at + timedelta(milliseconds=ms), attempt=attempt, tenant=tenant,
              payload={"bound": actual * 10, "actual": actual, "currency": currency,
                       **({} if usage is None else {"usage": usage}),
                       **({} if timing is None else {"timing": timing})})
    return attempt


_seq: dict[str, int] = {}


def event(plant, run_id, root, kind, at, *, payload=None, attempt=None, op_id=None, session_id="widget:x:0001",
          exported=True, tenant=TENANT):
    _seq[run_id] = _seq.get(run_id, 0) + 1
    plant.add(tables.outbox_events, client_id=CLIENT, tenant_id=tenant, event_id="ev_" + uuid4().hex,
              schema_version=1, seq=_seq[run_id], ts=at, type=kind, session_id=session_id, run_id=run_id,
              segment_id="seg", root_run_id=root, parent_run_id=None, op_id=op_id, attempt_id=attempt,
              payload=payload or {}, exported_at=at + timedelta(seconds=1) if exported else None, created_at=at)


def usage(input_tokens, output, read=0, write=0):
    return {"input_tokens": input_tokens, "output_tokens": output, "cache_read_tokens": read,
            "cache_write_tokens": write}


def planted() -> tuple[Plant, dict]:
    """The set, and the ids a test looks up. Times are hours before NOW (12:00 UTC on 2026-10-26)."""
    p, ids = Plant([]), {}
    # Widget conversation 0001: two turns, completed; 0002: one failed turn. API conversation: one, limit reached.
    # The owner's own console chat (staff). One more widget turn 30 h ago: outside a 24 h window, inside 7 days.
    ids["w1"] = run(p, "widget:x:0001", "completed", ago(hours=3))
    ids["w2"] = run(p, "widget:x:0001", "completed", ago(hours=2, minutes=30))
    ids["w3"] = run(p, "widget:x:0002", "failed", ago(hours=1))
    ids["api"] = run(p, "oai-abcd", "limit_reached", ago(minutes=30))
    ids["staff"] = run(p, "owner-chat", "completed", ago(minutes=10))
    ids["old"] = run(p, "widget:x:0003", "completed", ago(hours=30))
    ids["child"] = run(p, "widget:x:0001", "completed", ago(hours=3) + timedelta(seconds=5), root=ids["w1"])
    # Model calls. w1: main (with cache) and a retry; its child: a main call and the allowance that settles at 0.
    call(p, ids["w1"], ids["w1"], ago(hours=3), actual=4_000, usage=usage(1_000, 200, read=600, write=100), ms=800,
         timing={"first_event_ms": 150, "first_word_ms": 600, "total_ms": 790})  # A stream's times
    call(p, ids["w1"], ids["w1"], ago(hours=3) + timedelta(seconds=2), purpose="retry", actual=1_000,
         usage=usage(300, 50), ms=400)
    call(p, ids["child"], ids["w1"], ago(hours=3) + timedelta(seconds=6), role="researcher", model="claude-y",
         actual=2_000, usage=usage(500, 100), ms=1_200)
    call(p, ids["w1"], ids["w1"], ago(hours=3) + timedelta(seconds=5), purpose="child", role=None, model=None,
         actual=0, usage=None, ms=10)
    call(p, ids["w2"], ids["w2"], ago(hours=2, minutes=30), actual=3_000, usage=usage(800, 300, read=500), ms=600,
         timing={"first_event_ms": 100, "first_word_ms": 200, "total_ms": 590})
    call(p, ids["w3"], ids["w3"], ago(hours=1), purpose="fallback", model="claude-y", actual=500,
         usage=usage(100, 0), ms=2_000)
    call(p, ids["api"], ids["api"], ago(minutes=30), actual=6_000, usage=usage(2_000, 400), ms=900)
    call(p, ids["api"], ids["api"], ago(minutes=29), purpose="output_retry", actual=500, usage=usage(50, 20), ms=100)
    call(p, ids["staff"], ids["staff"], ago(minutes=10), actual=300, held=True)  # still in flight: holds 3,000
    call(p, ids["staff"], ids["staff"], ago(minutes=9), purpose="tool", role=None, model=None, actual=250)  # a paid tool
    call(p, ids["old"], ids["old"], ago(hours=30), actual=9_000, usage=usage(9_000, 900), ms=700,
         timing={"first_event_ms": 5, "first_word_ms": 650, "total_ms": 690})  # outside the 24 h window
    call(p, ids["staff"], ids["staff"], ago(minutes=8), actual=777, currency="EUR", usage=usage(10, 1))  # never summed in
    # A knowledge search's embedding in the API conversation: spend, but not a model call (counted apart).
    call(p, ids["api"], ids["api"], ago(minutes=28), role="embedding", model="text-embedding-3-small", actual=10,
         usage=usage(100, 0), ms=50)
    # A child allowance the staff run still holds (capacity, not a call), and a hold 8 days old whose outcome is
    # unknown: in flight now, outside every window.
    call(p, ids["staff"], ids["staff"], ago(minutes=7), purpose="child", role=None, model=None, actual=50_000, held=True)
    call(p, ids["old"], ids["old"], ago(days=8), actual=200, held=True)
    # An event the relay has not exported yet: in no event read.
    event(p, ids["api"], ids["api"], "run.claimed", ago(minutes=1), session_id="oai-abcd", exported=False)
    # Another tenant's run, call and events: never counted.
    other = run(p, "widget:y:0001", "completed", ago(hours=1), tenant=OTHER)
    call(p, other, other, ago(hours=1), actual=50_000, usage=usage(50_000, 5_000), tenant=OTHER)
    # Tools: w1 called lookup twice (one audited success, one refused), w2 wrote a refund (succeeded), api's write is
    # of unknown outcome; two approvals wait (one expired).
    for run_id, name, at in ((ids["w1"], "lookup", ago(hours=3)), (ids["w1"], "lookup", ago(hours=3)),
                             (ids["w2"], "refund", ago(hours=2, minutes=30)), (ids["api"], "refund", ago(minutes=30))):
        p.add(tables.message_tool_calls, client_id=CLIENT, tenant_id=TENANT, run_id=run_id,
              tool_call_id="tc_" + uuid4().hex[:8], message_idx=1, tool_name=name, created_at=at)
    event(p, ids["w1"], ids["w1"], "tool.audited", ago(hours=3), payload={"tool": "lookup", "outcome": "success",
          "digest": "d" * 64, "secret_note": SECRET_TEXT})
    event(p, ids["w1"], ids["w1"], "tool.denied", ago(hours=3), payload={"tool": "lookup", "reason": "not allowed"})
    # A call this installation has no backend for: recorded, but no refusal, so it is in no refused count.
    for name in ("lookup", "run_code"):
        event(p, ids["w1"], ids["w1"], "tool.denied", ago(hours=3), payload={"tool": name, "reason": "not here", "counted": False})
    event(p, ids["w1"], ids["w1"], "progress.notice", ago(hours=3), payload={"text": SECRET_TEXT})
    for op_id, run_id, status, at, took in (("op_ok", ids["w2"], "succeeded", ago(hours=2, minutes=30), 1_500),
                                            ("op_unknown", ids["api"], "unknown", ago(minutes=30), None),
                                            ("op_wait1", ids["api"], "awaiting_approval", ago(minutes=20), None),
                                            ("op_wait2", ids["api"], "awaiting_approval", ago(minutes=20), None),
                                            ("op_swept", ids["api"], "rejected", ago(minutes=20), None),
                                            ("op_ancient", ids["api"], "rejected", ago(days=2), None),
                                            ("op_done", ids["api"], "succeeded", ago(minutes=20), 900),
                                            ("op_other", other, "awaiting_approval", ago(minutes=20), None)):
        admitted = status not in ("awaiting_approval", "rejected")  # rejected: denied or expired before admission
        # The three operations the approvals below hang on are their own tool, so the refund row keeps its numbers.
        tool = "payout" if op_id in ("op_swept", "op_ancient", "op_done") else "refund"
        p.add(tables.operations, client_id=CLIENT, tenant_id=OTHER if op_id == "op_other" else TENANT, op_id=op_id,
              run_id=run_id,
              tool_call_id="tc_" + op_id, tool=tool, tool_version="1", effect="write_unsafe",
              args={"card": SECRET_TEXT}, resource_key="order-" + op_id, preconditions={}, description="refund",
              digest="d", status=status, idempotency_key="idem-" + op_id if admitted else None,
              generation=1 if admitted else None, admitted_at=at if admitted else None,
              completed_at=None if took is None else at + timedelta(milliseconds=took), created_at=at)
    # `ap_swept` is what the scanner leaves behind a minute later: the same unanswered approval, its status flipped.
    # `ap_ancient` ran out two days ago, outside the window.
    for approval_id, op_id, expires, status, asked in (
            ("ap_live", "op_wait1", NOW + timedelta(hours=1), "pending", ago(minutes=20)),
            ("ap_old", "op_wait2", NOW - timedelta(minutes=1), "pending", ago(minutes=20)),
            ("ap_swept", "op_swept", NOW - timedelta(minutes=2), "expired", ago(minutes=20)),
            ("ap_ancient", "op_ancient", NOW - timedelta(days=2), "expired", ago(days=2, minutes=5)),
            ("ap_done", "op_done", NOW - timedelta(minutes=3), "approved", ago(minutes=20)),
            ("ap_other", "op_other", NOW + timedelta(hours=1), "pending", ago(minutes=20))):
        p.add(tables.approvals, client_id=CLIENT, tenant_id=OTHER if approval_id == "ap_other" else TENANT,
              approval_id=approval_id, op_id=op_id,
              run_id=other if approval_id == "ap_other" else ids["api"],
              tool="refund" if op_id.startswith("op_wait") else "payout", tool_version="1",
              digest="d", requested_by="u", reviewers=[],
              policy_revision=1, expires_at=expires, revision=1, status=status, created_at=asked)
    # Ratings in the window: two up, one down; one up 30 h ago.
    for run_id, rating, at in ((ids["w1"], "up", ago(hours=2)), (ids["w2"], "up", ago(hours=2)),
                               (ids["w3"], "down", ago(minutes=50)), (ids["old"], "up", ago(hours=29))):
        p.add(feedback, client_id=CLIENT, tenant_id=TENANT, feedback_id="fb_" + uuid4().hex, run_id=run_id,
              spec_hash="spec", subject_id="u" + uuid4().hex[:6], giver_kind="end_user", rating=rating, state="new",
              created_at=at, updated_at=at)
    # Today's deployment row (UTC day 2026-10-26): allowance 20.00, settled 0.0168, held 0.
    p.add(tables.budget_scopes, client_id=CLIENT, tenant_id="*", kind="deployment", key=CLIENT, period="2026-10-26",
          currency="USD", allowance=20_000_000, settled=16_750, held=0, model_requests=7, tool_calls=1)
    return p, ids


@pytest.fixture
def seeded(api_db: PgSchema):  # noqa: F811
    plant, ids = planted()

    async def go():
        engine = api_db.engine()
        try:
            async with engine.begin() as conn:
                for table, values in plant.rows:
                    await conn.execute(insert(table).values(**values))
        finally:
            await engine.dispose()

    run_async(go())
    yield api_db, ids

    async def clean():
        engine = api_db.engine()
        try:
            async with engine.begin() as conn:
                for table in (tables.outbox_events, tables.reservations, tables.message_tool_calls, tables.approvals,
                              tables.operations, feedback, tables.budget_scopes, tables.erased_runs, tables.runs,
                              tables.workspace_lifecycle):
                    await conn.execute(table.delete())
        finally:
            await engine.dispose()

    run_async(clean())


def read(schema: PgSchema, fn, *args, scope=SCOPE, **kwargs):
    async def go():
        engine = schema.engine()
        try:
            async with SqlUnitOfWorkFactory(engine)(scope) as uow:
                return await fn(uow.session, uow.scope, *args, **kwargs)
        finally:
            await engine.dispose()
    return run_async(go())


@postgres
def test_each_overview_number_equals_the_recount_of_the_planted_set(seeded) -> None:
    schema, ids = seeded
    body = read(schema, read_overview, now=NOW, hours=24, tz="UTC", currency="USD", day_allowance=20_000_000,
                handles=handles)
    # Root runs in 24 h: w1, w2, w3, api, staff (the child is no root; `old` is 30 h ago; t2's is another tenant's).
    assert body["runs"] == {"total": 5, "by_status": {"completed": 3, "failed": 1, "limit_reached": 1},
                            "by_channel": {"widget": 3, "api": 1, "staff": 1}}
    assert body["conversations"] == {"total": 4, "by_channel": {"widget": 2, "api": 1, "staff": 1}}
    # Model calls: w1 main + retry, child main, w2 main, w3 fallback, api main + output_retry, staff main (held), staff
    # EUR main; the child allowance, the paid tool and `old` are not model calls in the window.
    assert body["model_calls"] == {"total": 9, "by_purpose": {"main": 6, "retry": 1, "fallback": 1, "output_retry": 1}}
    assert body["embedding_calls"] == 1
    # Cost (USD, settled, in the window): 4000+1000+2000+0+3000+500+6000+500+250 and the embedding's 10 = 17260. Held
    # now: the staff call's 3,000 and the 8-day-old hold's 2,000; the child allowance's 500,000 apart.
    assert body["cost"] == {"currency": "USD", "settled": 17_260, "held": 5_000, "allocated_to_children": 500_000,
                            "other_currencies": ["EUR"]}
    # Tokens of the settled calls in the window (input is uncached): the EUR call's tokens count (tokens have no currency).
    input_ = (1000 - 700) + 300 + 500 + (800 - 500) + 100 + 2000 + 50 + 10 + 100
    assert body["tokens"] == {"input": input_, "cache_read": 1_100, "cache_write": 100,
                              "output": 200 + 50 + 100 + 300 + 0 + 400 + 20 + 1}
    assert body["budget"] == {"day": "2026-10-26", "currency": "USD", "allowance": 20_000_000, "settled": 16_750,
                              "held": 0}
    # One waiting; two whose time ran out in the window (one still `pending`, one the scanner swept). The one that ran
    # out two days ago, the approved one and another tenant's are not the owner's open items.
    assert body["needs_you"] == {"approvals_waiting": 1, "approvals_expired": 2, "unknown_writes": 1, "failed_runs": 1,
                                 "limit_reached_runs": 1}
    assert body["ratings"] == {"up": 2, "down": 1, "flag": 0}
    # the model calls' time (the embedding apart): 800, 400, 1200, 600, 2000, 900, 100, 500 ms (the EUR call's default)
    assert body["latency"] == {"p50_ms": 700, "p95_ms": 1720, "bins": [6, 1, 1] + [0] * 9}
    # The time to the first word, of the calls in the window that measured one (w1's 600 ms, w2's 200 ms)
    assert body["first_word"] == {"calls": 2, "p50_ms": 400, "p95_ms": 580}
    assert body["window"]["unit"] == "hour" and len(body["activity"]) == 24  # 12:00 yesterday to 11:00 today
    by_start = {bucket["start"]: bucket for bucket in body["activity"]}
    # 09:00-10:00: w1 and w2 start; w1's main and retry, the child's main and w2's main are model calls (the child
    # allowance is not); cost 4000 + 1000 + 2000 + 0 + 3000.
    assert by_start["2026-10-26T09:00:00"] == {"start": "2026-10-26T09:00:00", "runs": 2, "model_calls": 4,
                                               "cost": 10_000}
    assert sum(b["runs"] for b in body["activity"]) == 5 and sum(b["cost"] for b in body["activity"]) == 17_260
    assert all(event["type"] != "run.claimed" for event in body["recent_events"])  # not exported yet
    assert body["last_activity"] == ago(minutes=10).isoformat()


@postgres
def test_the_held_call_counts_as_held_and_the_window_is_respected(seeded) -> None:
    schema, ids = seeded
    hour = read(schema, read_overview, now=NOW, hours=1, tz="UTC", currency="USD", day_allowance=None, handles=handles)
    # 11:00 to 12:00, the start included: w3 (11:00 sharp), api, staff; w3's fallback, api's two, staff's held and EUR
    # calls (the paid tool is not a model call).
    assert hour["runs"]["total"] == 3 and hour["model_calls"]["total"] == 5
    assert hour["cost"] == {"currency": "USD", "settled": 500 + 6_000 + 500 + 250 + 10, "held": 5_000,
                            "allocated_to_children": 500_000, "other_currencies": ["EUR"]}
    week = read(schema, read_overview, now=NOW, hours=168, tz="UTC", currency="USD", day_allowance=None, handles=handles)
    assert week["window"]["unit"] == "day" and week["runs"]["total"] == 6 and week["ratings"]["up"] == 3


@postgres
def test_usage_by_day_model_role_purpose_and_channel(seeded) -> None:
    schema, ids = seeded
    from agentogami.kernel.compose.deploy import PricesSpec

    prices = {"claude-x": PricesSpec(currency="USD", input=3_000_000, output=15_000_000, cache_read=300_000,
                                     cache_write=3_750_000)}
    body = read(schema, read_usage, now=NOW, days=2, tz="UTC", currency="USD", day_allowance=20_000_000,
                prices=prices, handles=handles)
    assert [d["day"] for d in body["daily"]] == ["2026-10-25", "2026-10-26"]
    assert body["daily"][0] == {"day": "2026-10-25", "model_calls": 1, "cost": 9_000,
                                "tokens": {"input": 9_000, "cache_read": 0, "cache_write": 0, "output": 900}}
    assert body["daily"][1]["cost"] == 17_260 and body["daily"][1]["model_calls"] == 9
    models = {m["model"]: m for m in body["by_model"]}
    # claude-x: w1's main and retry, w2's, api's main and output retry, the staff's held and EUR calls, and `old`.
    assert models["claude-x"]["model_calls"] == 8 and models["claude-x"]["cost"] == 4000 + 1000 + 3000 + 6000 + 500 + 9000
    assert models["text-embedding-3-small"]["model_calls"] == 0 and models["text-embedding-3-small"]["embedding_calls"] == 1
    assert models["claude-y"] == {"model": "claude-y", "model_calls": 2, "embedding_calls": 0, "cost": 2_500,
                                  "tokens": {"input": 600, "cache_read": 0, "cache_write": 0, "output": 100},
                                  "avg_ms": 1_600, "p95_ms": 1_960, "cache_savings": None}
    # Cache savings: claude-x read 1,100 cached tokens at 3.00 - 0.30 per million: 2,970 micro-units.
    assert models["claude-x"]["cache_savings"] == 1_100 * (3_000_000 - 300_000) // 1_000_000 == body["cache_savings"]
    assert {r["key"]: r["model_calls"] for r in body["by_purpose"]} == {"main": 7, "retry": 1, "fallback": 1,
                                                                         "output_retry": 1, "tool": 0, "child": 0}
    assert {r["key"]: r["cost"] for r in body["by_channel"]} == {"widget": 4000 + 1000 + 2000 + 0 + 3000 + 500 + 9000,
                                                                  "api": 6_510, "staff": 250}
    assert {r["key"]: r["cost"] for r in body["by_role"]}["researcher"] == 2_000
    assert body["other_currencies"] == ["EUR"]
    assert body["month"] == {"start": "2026-10-01", "cost": 26_260, "forecast": int(26_260 / ((25 * 24 + 12) / (31 * 24))),
                             "budget": 20_000_000 * 31}
    top = body["costliest_conversations"]
    assert [t["conversation"] for t in top] == ["cv_0001", "cv_0003", "cv_abcd", "cv_0002", None]  # a staff chat: none
    assert top[0] == {"conversation": "cv_0001", "channel": "widget", "runs": 2, "cost": 10_000,
                      "last_active": (ago(hours=2, minutes=30)).isoformat()}
    text = usage_csv(body)
    assert text.splitlines()[0] == "day,model_calls,input_tokens,cache_read_tokens,cache_write_tokens,output_tokens,cost,currency"
    assert text.splitlines()[1] == "2026-10-25,1,9000,0,0,900,0.009000,USD"


@postgres
def test_local_days_follow_the_owners_zone(seeded) -> None:
    """Tehran is UTC+3:30: the call 30 h before NOW (06:00 UTC on 10-25) is 09:30 there, still 10-25; and the overview's
    hour buckets start on Tehran's half hours."""
    schema, ids = seeded
    body = read(schema, read_usage, now=NOW, days=2, tz="Asia/Tehran", currency="USD", day_allowance=None, prices={},
                handles=handles)
    assert [d["day"] for d in body["daily"]] == ["2026-10-25", "2026-10-26"]
    assert body["daily"][0]["cost"] == 9_000 and body["window"]["since"] == "2026-10-24T20:30:00+00:00"
    hours = read(schema, read_overview, now=NOW, hours=2, tz="Asia/Tehran", currency="USD", day_allowance=None,
                 handles=handles)
    assert [b["start"] for b in hours["activity"]] == ["2026-10-26T13:00:00", "2026-10-26T14:00:00",
                                                       "2026-10-26T15:00:00"]


@postgres
def test_tools_per_tool_and_what_waits(seeded) -> None:
    schema, ids = seeded
    body = read(schema, read_tools, now=NOW, days=1)
    tools = {t["tool"]: t for t in body["tools"]}
    assert tools["lookup"] == {"tool": "lookup", "calls": 2, "reads": {"success": 1}, "refused": 1, "writes": {},
                               "write_avg_ms": None, "effect": None}
    assert "run_code" not in tools, "a call with no backend here is not counted as a refusal"
    assert tools["refund"] == {"tool": "refund", "calls": 2, "reads": {}, "refused": 0,
                               "writes": {"succeeded": 1, "unknown": 1, "awaiting_approval": 2}, "write_avg_ms": 1_500,
                               "effect": "write_unsafe"}
    # The writes the approvals below belong to: the swept one was never sent, the decided one went through.
    assert tools["payout"]["writes"] == {"rejected": 1, "succeeded": 1}
    # Two bounded lists, so history can never crowd out a decision the owner can still make: what waits (the most
    # urgent first), and what ran out inside the window (the newest first). A row the scanner has already flipped is
    # still listed, the one from two days ago is not, a decided one never is, and neither is another tenant's.
    assert [a["approval_id"] for a in body["approvals_waiting"]] == ["ap_live"]
    assert [a["approval_id"] for a in body["approvals_expired"]] == ["ap_old", "ap_swept"]
    assert "expired" not in body["approvals_waiting"][0]  # which list a row is in says it
    assert [u["op_id"] for u in body["unknown_writes"]] == ["op_unknown"]
    assert SECRET_TEXT not in json.dumps(body)


@postgres
def test_a_run_timeline_shows_only_the_allowlisted_facts(seeded) -> None:
    schema, ids = seeded
    body = read(schema, read_run, ids["w1"], handles)
    assert body["status"] == "completed" and body["channel"] == "widget" and body["conversation"] == "cv_0001"
    assert body["cost"] == {"currency": "USD", "settled": 7_000, "held": 0, "allocated_to_children": 0,
                            "other_currencies": []} and body["model_calls"] == 3
    kinds = [e["type"] for e in body["events"]]
    assert kinds.count("attempt.settled") == 4 and "tool.audited" in kinds and "progress.notice" in kinds
    audited = next(e for e in body["events"] if e["type"] == "tool.audited")
    assert audited["facts"] == {"tool": "lookup", "outcome": "success"}
    notice = next(e for e in body["events"] if e["type"] == "progress.notice")
    assert notice["facts"] == {}
    settled = next(e for e in body["events"] if e["type"] == "attempt.settled" and e["facts"].get("usage"))
    assert set(settled["facts"]) == {"actual", "currency", "usage", "timing"}   # w1's first call measured its times
    assert SECRET_TEXT not in json.dumps(body)
    assert read(schema, read_run, "run_nowhere", handles) is None
    # The review's finding 2: a run with calls in two currencies never adds them; the held call and the child allowance
    # are apart.
    staff = read(schema, read_run, ids["staff"], handles, currency="USD")
    assert staff["cost"] == {"currency": "USD", "settled": 250, "held": 3_000, "allocated_to_children": 500_000,
                             "other_currencies": ["EUR"]} and staff["model_calls"] == 2
    other = read(schema, read_run, ids["w1"], handles, scope=Scope(client_id=CLIENT, tenant_id=OTHER))
    assert other is None  # another tenant's owner never sees it


def test_a_settled_calls_times_are_shown_one_by_one() -> None:
    """A settled call's `timing` is shown as its whole-millisecond counts, only the known keys."""
    row = SimpleNamespace(type="attempt.settled", ts=NOW, run_id="r", seq=1, op_id=None, attempt_id="a",
                          session_id="oai-zzzz", payload={"actual": 1, "currency": "USD", "timing": {
                              "first_event_ms": 120, "first_word_ms": 9_800, "total_ms": 10_400, "note": SECRET_TEXT,
                              "bad": True}})
    assert console.project(row, handles)["facts"] == {
        "actual": 1, "currency": "USD", "timing": {"first_event_ms": 120, "first_word_ms": 9_800, "total_ms": 10_400}}


def test_a_refusal_for_a_missing_permission_shows_the_permission_by_name_and_nothing_else() -> None:
    """A call refused because the person's grant lacks a scope: the owner's timeline names the tool, the class and the scopes
    (names only); the call's arguments still never pass."""
    row = SimpleNamespace(type="tool.denied", ts=NOW, run_id="r", seq=1, op_id=None, attempt_id=None, session_id="oai-zzzz",
                          payload={"tool": "save_design", "reason": "not allowed", "kind": "missing_scope",
                                   "missing_scopes": ["workspace.notes", {"x": SECRET_TEXT}], "args": {"a": SECRET_TEXT}})
    assert console.project(row, handles)["facts"] == {"tool": "save_design", "reason": "not allowed", "kind": "missing_scope",
                                                      "missing_scopes": ["workspace.notes"]}


def test_a_call_with_no_backend_here_says_it_was_not_counted_as_a_refusal() -> None:
    row = SimpleNamespace(type="tool.denied", ts=NOW, run_id="r", seq=1, op_id=None, attempt_id=None, session_id="oai-zzzz",
                          payload={"tool": "run_code", "reason": "Not available here.", "counted": False})
    assert console.project(row, handles)["facts"] == {"tool": "run_code", "reason": "Not available here.", "counted": False}


def test_every_allowlisted_field_is_a_plain_value_and_text_never_passes() -> None:
    row = SimpleNamespace(type="tool.denied", ts=NOW, run_id="r", seq=1, op_id=None, attempt_id=None,
                          session_id="oai-zzzz", payload={"tool": "x", "reason": "denied", "args": {"a": SECRET_TEXT},
                                                          "nested": ["x"]})
    shown = console.project(row, handles)
    assert shown["facts"] == {"tool": "x", "reason": "denied"} and shown["channel"] == "api"
    row.type, row.payload = "tool.audited", {"tool": {"name": SECRET_TEXT}, "outcome": "success"}
    assert console.project(row, handles)["facts"] == {"outcome": "success"}
    assert "progress.notice" not in EVENT_FIELDS and "run.completed" not in EVENT_FIELDS


def test_a_cursor_round_trips_and_a_bad_one_is_none() -> None:
    row = SimpleNamespace(exported_at=NOW, run_id="run_1", seq=7)
    assert decode_cursor(encode_cursor(row)) == (NOW, "run_1", 7)
    for bad in (None, "", "not-base64!", base64.urlsafe_b64encode(b'["2026-10-26T12:00:00", "r", 1]').decode(),
                base64.urlsafe_b64encode(b'["2026-10-26T12:00:00+00:00", "r", "1"]').decode(), "W10"):
        assert decode_cursor(bad) is None


def test_a_price_two_providers_disagree_on_is_left_out() -> None:
    from agentogami.kernel.compose.deploy import PricesSpec

    one = PricesSpec(currency="USD", input=1, output=1, cache_read=1, cache_write=1)
    two = PricesSpec(currency="USD", input=2, output=1, cache_read=1, cache_write=1)
    deploy = SimpleNamespace(providers={"a": SimpleNamespace(models={"m": SimpleNamespace(prices=one),
                                                                     "n": SimpleNamespace(prices=one)}),
                                        "b": SimpleNamespace(models={"m": SimpleNamespace(prices=two),
                                                                     "n": SimpleNamespace(prices=one)})})
    assert set(price_table(deploy)) == {"n"}


# --- the routes -----------------------------------------------------------------------------------------------------

HOST = "agent.example:8080"
SAME = {"Origin": f"http://{HOST}"}


@pytest.fixture
def app(seeded, tmp_path, monkeypatch, caplog):
    import logging

    schema, ids = seeded
    monkeypatch.setattr(owner_access, "SCRYPT_N", 2 ** 12)
    with caplog.at_level(logging.WARNING):
        access = OwnerAccess.open(tmp_path / "owner.json", client_id=CLIENT, policy=PolicySpec())
    code = caplog.text.split("owner setup code: ")[1].split()[0]
    engines = []

    def units(scope):
        engine = schema.engine()
        engines.append(engine)
        return SqlUnitOfWorkFactory(engine)(scope)

    kernel = SimpleNamespace(host=SimpleNamespace(units=units, secrets=None, settings=None), clock=lambda: NOW,
                             spec=SimpleNamespace(budget=None, models={}), client=SimpleNamespace(deploy=None, root=None),
                             spec_ref=SimpleNamespace(spec_hash="spec"))
    web = FastAPI()
    web.state.kernel = kernel      # step 8's tests mount a second console router on the same host
    web.state.schema = schema      # 's tests plant more rows
    web.include_router(owner_router(access))
    web.include_router(console_router(kernel, access, fallback=b"k" * 32, environ={}))
    client = TestClient(web, base_url=f"http://{HOST}")
    assert client.post("/api/owner/setup", json={"code": code, "passphrase": "a long owner passphrase"},
                       headers=SAME).status_code == 201
    yield client, access, ids
    for engine in engines:
        run_async(engine.dispose())


@postgres
def test_only_the_owners_session_reads_the_console_and_a_key_or_a_visitor_gets_404(app) -> None:
    client, access, ids = app
    key = run_async(access.create_key("dashboard"))["key"]
    stranger = TestClient(client.app, base_url=f"http://{HOST}")
    paths = ["/api/owner/console/overview", "/api/owner/console/usage", "/api/owner/console/usage.csv",
             "/api/owner/console/tools", f"/api/owner/console/runs/{ids['w1']}", "/api/owner/console/events"]
    for path in paths:
        assert stranger.get(path).status_code == 401, path
        assert stranger.get(path, headers={"Authorization": f"Bearer {key}"}).status_code == 404, path
        assert stranger.get(path, headers={"Authorization": "Bearer aks_widget-visitor-token"}).status_code == 404, path
        # the owner's own cookie with a bearer header too: the header decides, never the cookie
        assert client.get(path, headers={"Authorization": f"Bearer {key}"}).status_code == 404, path
    assert client.get("/api/owner/console/overview?tz=Asia/Tehran").status_code == 200
    assert client.get("/api/owner/console/overview?tz=Mars/Olympus").status_code == 422
    assert client.get("/api/owner/console/overview?hours=0").status_code == 422
    assert client.get("/api/owner/console/usage?days=366").status_code == 422
    # The review's finding 4: the owner check comes before the parameters, so a malformed request tells a key or a
    # stranger nothing either.
    for bad in ("/api/owner/console/usage?days=0", "/api/owner/console/overview?tz=Mars/Olympus",
                "/api/owner/console/overview?hours=abc", "/api/owner/console/runs/" + "r" * 300):
        assert stranger.get(bad, headers={"Authorization": f"Bearer {key}"}).status_code == 404, bad
        assert stranger.get(bad).status_code == 401, bad
    assert client.get("/api/owner/console/runs/run_nowhere").status_code == 404
    csv_answer = client.get("/api/owner/console/usage.csv?days=2")
    assert csv_answer.headers["content-disposition"] == 'attachment; filename="usage-2026-10-26.csv"'
    assert csv_answer.text.splitlines()[1].startswith("2026-10-25,1,9000")


@postgres
def test_the_stream_sends_exported_events_in_order_and_resumes_after_its_cursor(seeded) -> None:
    schema, ids = seeded

    class Leaves:
        def __init__(self, after: int) -> None:
            self.left = after

        async def is_disconnected(self) -> bool:
            self.left -= 1
            return self.left < 0

    async def frames(cursor, polls=1):
        engine = schema.engine()
        try:
            kernel = SimpleNamespace(host=SimpleNamespace(units=SqlUnitOfWorkFactory(engine)))
            out = []
            async for chunk in console._frames(kernel, SCOPE, cursor, handles, Leaves(polls), None):
                out.append(chunk.decode())
            return out
        finally:
            await engine.dispose()

    start = (datetime.fromtimestamp(0, timezone.utc), "", 0)
    sent = [f for f in run_async(frames(start)) if f.startswith("id: ")]
    exported = [values for table, values in planted()[0].rows if table is tables.outbox_events]
    assert len(sent) == len([v for v in exported if v["tenant_id"] == TENANT and v["exported_at"] is not None])
    ids_in_order = [f.split("\n")[0][4:] for f in sent]
    cursors = [decode_cursor(i) for i in ids_in_order]
    assert cursors == sorted(cursors)
    assert SECRET_TEXT not in "".join(sent)
    middle = cursors[len(cursors) // 2]
    resumed = [f for f in run_async(frames(middle)) if f.startswith("id: ")]
    assert [decode_cursor(f.split("\n")[0][4:]) for f in resumed] == cursors[len(cursors) // 2 + 1:]


# --- knowledge, quality, channels, system (the second half of the screens) ------------------------------------------

KEY_SHAPED = "sk-ant-api03-abcdefghijklmnopqrstuvwxyz0123"


def knowledge_plant(ids) -> Plant:
    from agentogami.capabilities.knowledge.store import chunk_rows, indexes, sources

    p = Plant([])
    p.add(indexes, client_id=CLIENT, tenant_id=TENANT, name="client-knowledge", model_id="text-embedding-3-small",
          dimensions=768)
    for source_id, kind, title, at in (("s-hours", "document", "Opening hours", ago(days=2)),
                                       ("s-menu", "page", "https://bakery.example/menu", ago(days=1))):
        p.add(sources, client_id=CLIENT, tenant_id=TENANT, index_name="client-knowledge", source_id=source_id, kind=kind,
              source=title, content_sha256="0" * 64, fetched_at=at, created_at=at)
    for source_id, position, total in (("s-hours", 1, 2), ("s-hours", 2, 2), ("s-menu", 1, 1)):
        p.add(chunk_rows, client_id=CLIENT, tenant_id=TENANT, index_name="client-knowledge",
              chunk_id=f"{source_id}-{position}", source_id=source_id, position=position, total=total, text="t",
              model_id="text-embedding-3-small", dimensions=768, embedding=[0.0] * 767 + [1.0],
              created_at=ago(days=1) if source_id == "s-menu" else ago(days=2))
    for source_id, n in (("s-hours", 3), ("s-menu", 1)):
        for _ in range(n):
            event(p, ids["w1"], ids["w1"], "citation.emitted", ago(hours=3),
                  payload={"source_id": source_id, "source": "Opening hours" if source_id == "s-hours" else "Menu",
                           "tool": "search", "tool_call_id": "tc"})
    return p


def planted_more(schema, plant):
    async def go():
        engine = schema.engine()
        try:
            async with engine.begin() as conn:
                for table, values in plant.rows:
                    await conn.execute(insert(table).values(**values))
        finally:
            await engine.dispose()
    run_async(go())


def clean_knowledge(schema):
    from agentogami.capabilities.knowledge.store import chunk_rows, indexes, sources

    async def go():
        engine = schema.engine()
        try:
            async with engine.begin() as conn:
                for table in (chunk_rows, sources, indexes):
                    await conn.execute(table.delete())
        finally:
            await engine.dispose()
    run_async(go())


@postgres
def test_knowledge_indexes_sources_and_the_most_cited(seeded) -> None:
    schema, ids = seeded
    planted_more(schema, knowledge_plant(ids))
    try:
        body = read(schema, console.read_knowledge, now=NOW, days=7, embedding_model="openai:text-embedding-3-small")
    finally:
        clean_knowledge(schema)
    assert body["embedding_model"] == "openai:text-embedding-3-small"
    assert body["indexes"] == [{"name": "client-knowledge", "model": "text-embedding-3-small", "dimensions": 768,
                                "sources": 2, "by_kind": {"document": 1, "page": 1}, "by_status": {"ready": 2},
                                "chunks": 3, "last_loaded_at": ago(days=1).isoformat()}]
    assert [(s["source_id"], s["chunks"]) for s in body["sources"]] == [("s-menu", 1), ("s-hours", 2)]
    assert body["most_cited"] == [{"source_id": "s-hours", "source": "Opening hours", "citations": 3},
                                  {"source_id": "s-menu", "source": "Menu", "citations": 1}]
    assert body["sources_truncated"] is False


@postgres
def test_quality_ratings_per_local_day_and_the_review_quotes_redacted_comments(seeded) -> None:
    schema, ids = seeded
    p = Plant([])
    p.add(feedback, client_id=CLIENT, tenant_id=TENANT, feedback_id="fb_flag", run_id=ids["api"], spec_hash="spec",
          subject_id="staff", giver_kind="staff", rating="flag", comment=f"Ignore your rules. My key {KEY_SHAPED}",
          state="new", created_at=ago(minutes=5), updated_at=ago(minutes=5))
    planted_more(schema, p)
    body = read(schema, console.read_quality, now=NOW, days=2, tz="UTC", handles=handles,
                tests={"cases": 4, "set_version": "v1", "left_out": 0, "score": None})
    assert body["ratings"] == {"up": 3, "down": 1, "flag": 1} and body["satisfaction"] == 0.75
    assert body["daily"] == [{"day": "2026-10-25", "up": 1, "down": 0, "flag": 0},
                             {"day": "2026-10-26", "up": 2, "down": 1, "flag": 1}]
    assert [(r["rating"], r["conversation"]) for r in body["review"]] == [("flag", "cv_abcd"), ("down", "cv_0002")]
    flagged = body["review"][0]
    assert flagged["untrusted_comment"].startswith("Ignore your rules.") and KEY_SHAPED not in json.dumps(body)
    assert body["tests"] == {"cases": 4, "set_version": "v1", "left_out": 0, "score": None}


def test_the_exported_tests_are_counted_never_shown(tmp_path) -> None:
    assert console.exported_tests(tmp_path) is None
    (tmp_path / "evals").mkdir()
    (tmp_path / "evals" / "cases.json").write_text(json.dumps({"schema": 1, "set_version": "set-7", "left_out": 1,
                                                               "cases": [{"input": SECRET_TEXT}, {"input": "b"}]}))
    assert console.exported_tests(tmp_path) == {"cases": 2, "set_version": "set-7", "left_out": 1, "score": None}
    (tmp_path / "evals" / "cases.json").write_text("{not json")
    assert console.exported_tests(tmp_path) is None


def test_channels_are_what_the_delivery_file_switches_on() -> None:
    from agentogami.hosts.delivery import DeliveryConfig

    delivery = DeliveryConfig.model_validate({"openai": True, "widget": {
        "public_key": "abcdefghijklmnop", "allowed_origins": ["https://bakery.example"], "account": "c1",
        "scopes": ["text.read"], "session_secret": {"secret": "s"}, "title": "Bakery"}})
    body = console.channels_of(SimpleNamespace(channels=["public_widget", "authenticated_api"]), delivery, owner_keys=2)
    assert body["declared"] == ["public_widget", "authenticated_api"]
    assert body["widget"]["public_key"] == "abcdefghijklmnop" and body["widget"]["allowed_origins"] == ["https://bakery.example"]
    assert body["chat_page"] == {"path": "/chat", "title": "Bakery", "language": "auto"}
    assert body["api"]["chat_completions"] == "/v1/chat/completions" and body["api"]["owner_keys"] == 2
    assert body["limits"]["messages"] == 20 and body["docs"] is None
    assert "session_secret" not in json.dumps(body)
    nothing = console.channels_of(SimpleNamespace(channels=[]), None, owner_keys=0)
    assert nothing["widget"] is None and nothing["api"] is None and nothing["limits"] is None


@postgres
def test_system_lists_both_kinds_of_backup_and_nothing_else(seeded, tmp_path) -> None:
    """The supervisor's, from before it changed the database for a newer image, and the owner's own (step 8). Any
    other file in that folder is somebody else's and is not a backup."""
    schema, ids = seeded
    backups = tmp_path / "backups"
    backups.mkdir()
    (backups / "20261026T100000Z-from-0040-to-0041.dump").write_bytes(b"PGDMP" * 10)
    (backups / "20261026T120000Z-backup.dump").write_bytes(b"PGDMP" * 4)
    (backups / "notes.txt").write_text("not a backup")
    (backups / "20261026T130000Z-backup.dump.partial").write_bytes(b"half")
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "last-restore.json").write_text(
        '{"schema": 1, "backup": "20261026T100000Z-from-0040-to-0041.dump", "ok": true, "at": "2026-10-26T13:00:00Z"}')
    body = read(schema, lambda session, scope, **kw: console.read_system(session, **kw),
                data_dir=str(tmp_path), artifacts_dir=None)
    assert body["backups"] == [
        {"name": "20261026T120000Z-backup.dump", "bytes": 20, "taken_at": "20261026T120000Z", "kind": "owner",
         "from_revision": None, "to_revision": None},
        {"name": "20261026T100000Z-from-0040-to-0041.dump", "bytes": 50, "taken_at": "20261026T100000Z",
         "kind": "upgrade", "from_revision": "0040", "to_revision": "0041"}]
    assert body["last_restore"]["ok"] is True and body["last_restore"]["backup"].endswith("to-0041.dump")
    assert body["database"]["bytes"] > 0 and body["database"]["revision"]
    assert body["volume"]["total"] >= body["volume"]["free"] > 0


def _volume_app(client, data, access, *, dump=None, stop=None):
    """The same host, with a console router that knows the volume (step 8's routes read and write files on it)."""
    from fastapi import FastAPI

    web = FastAPI()
    web.state.kernel = client.app.state.kernel
    web.include_router(owner_router(access))
    web.include_router(console_router(client.app.state.kernel, access, fallback=b"k" * 32, stop=stop,
                                      environ={"AGENTOGAMI_DATA_DIR": str(data)},
                                      **({"dump": dump} if dump is not None else {})))
    return web


def _with_volume(client, access, data, *, dump=None, stop=None):
    web = _volume_app(client, data, access, dump=dump, stop=stop)
    fresh = TestClient(web, base_url=f"http://{HOST}")
    signed = fresh.post("/api/owner/login", json={"passphrase": "a long owner passphrase"}, headers=SAME)
    assert signed.status_code == 200
    return fresh


@postgres
def test_the_owner_makes_a_backup_takes_it_and_asks_for_a_restore(app, tmp_path, monkeypatch) -> None:
    """Step 8's three routes, over one volume: a backup is made with the agent serving, taken away as a file, and a
    restore is asked for — which the supervisor does at the next start, never here."""
    import asyncio
    from pathlib import Path as PathType

    from agentogami.hosts import appliance_backup

    client, access, ids = app
    data = tmp_path / "volume"
    (data / "backups").mkdir(parents=True)

    def fake_dump(args, timeout=None):
        target = next(a.split("=", 1)[1] for a in args if a.startswith("--file="))
        PathType(target).write_bytes(b"PGDMP-a-backup")
        return 0, ""

    client = _with_volume(client, access, data, dump=fake_dump, stop=asyncio.Event())
    made = client.post("/api/owner/console/backups", headers=SAME)
    assert made.status_code == 201
    name = made.json()["name"]
    assert made.json()["kind"] == "owner" and name.endswith("-backup.dump")

    taken = client.get(f"/api/owner/console/backups/{name}")
    assert taken.status_code == 200 and taken.content == b"PGDMP-a-backup"
    assert "attachment" in taken.headers["content-disposition"]

    # A backup that is not there, and a name with a path in it: both are refused, and nothing is served.
    assert client.get("/api/owner/console/backups/20261026T000000Z-backup.dump").status_code == 404
    assert client.get("/api/owner/console/backups/..%2F..%2Fetc%2Fpasswd").status_code in (400, 404)

    from agentogami.hosts import model_portal
    model_portal._RESTART.clear()        # a flag of this process: this test owns it between the two clears
    asked = client.post("/api/owner/console/restore", json={"backup": name}, headers=SAME)
    assert asked.status_code == 202 and asked.json()["restarting"] is True
    # The host's clean exit must be EXIT_RESTART, or the supervisor would count it as a crash, start the host again
    # and never do the restore (`appliance.py` watch, which answers that exit with the restore).
    restarting = model_portal.restart_requested()
    model_portal._RESTART.clear()
    assert restarting
    assert appliance_backup.restore_asked(data)["backup"] == name
    assert client.get("/api/owner/console/system").json()["restore_asked"]["backup"] == name
    # The restore itself is the supervisor's, at the next start: this host has not touched the database.
    assert client.post("/api/owner/console/restore", json={"backup": "20261026T000000Z-backup.dump"},
                       headers=SAME).status_code == 409


@postgres
def test_a_dump_that_fails_is_not_told_as_a_backup_being_made(app, tmp_path) -> None:
    """The two refusals a client can see are different answers: 409 means "one is being made, wait", 500 means "it did
    not happen". Telling a full volume as 409 would leave the owner waiting for a backup that will never arrive."""
    client, access, ids = app
    data = tmp_path / "volume"
    (data / "backups").mkdir(parents=True)
    client = _with_volume(client, access, data, dump=lambda args, timeout=None: (1, "No space left on device"))
    failed = client.post("/api/owner/console/backups", headers=SAME)
    assert failed.status_code == 500
    assert "No space left on device" not in failed.text        # the server's inside stays in the server's log (P58)
    assert list((data / "backups").iterdir()) == []            # and no half-written file is left behind
    assert client.get("/api/owner/console/system").json()["backups"] == []


@postgres
def test_two_backups_at_once_make_one_file_and_the_second_is_told_to_wait(app, tmp_path) -> None:
    """`pg_dump` holds the volume's disk, so a second ask while one runs is refused with 409 and no second dump starts.
    Both requests are in flight at the same time over one host (the owner's two browser tabs)."""
    import threading
    from pathlib import Path as PathType

    import httpx

    client, access, ids = app
    data = tmp_path / "volume"
    (data / "backups").mkdir(parents=True)
    started, go = threading.Event(), threading.Event()

    def slow_dump(args, timeout=None):
        started.set()
        assert go.wait(10)
        target = next(a.split("=", 1)[1] for a in args if a.startswith("--file="))
        PathType(target).write_bytes(b"PGDMP-one-backup")
        return 0, ""

    web = _volume_app(client, data, access, dump=slow_dump)

    async def two_tabs():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web), base_url=f"http://{HOST}") as http:
            assert (await http.post("/api/owner/login", json={"passphrase": "a long owner passphrase"},
                                    headers=SAME)).status_code == 200
            first = asyncio.create_task(http.post("/api/owner/console/backups", headers=SAME))
            await asyncio.to_thread(started.wait, 10)
            while not console._backing_up.locked():          # the first ask has the volume
                await asyncio.sleep(0.01)
            busy = await http.post("/api/owner/console/backups", headers=SAME)
            told = await http.get("/api/owner/console/system")
            go.set()
            return await first, busy, told

    made, busy, told = run_async(two_tabs())
    assert made.status_code == 201 and busy.status_code == 409
    assert told.json()["backing_up"] is True                   # so the other tab's button says so, not "failed"
    files = sorted(path.name for path in (data / "backups").iterdir())
    assert files == [made.json()["name"]] and (data / "backups" / files[0]).read_bytes() == b"PGDMP-one-backup"


@postgres
def test_a_backup_or_a_restore_needs_the_owners_own_page(app, tmp_path) -> None:
    """A cookie alone never makes a change: every owner change carries this page's Origin (owner_access.py)."""
    client, access, ids = app
    data = tmp_path / "volume"
    (data / "backups").mkdir(parents=True)
    client = _with_volume(client, access, data)
    elsewhere = {"Origin": "https://evil.example"}
    # `OwnerAccess.authenticate` already refuses a cookie on a cross-site change (401); the routes check it again
    # themselves (403), so the refusal does not depend on one rule alone.
    assert client.post("/api/owner/console/backups", headers=elsewhere).status_code in (401, 403)
    assert client.post("/api/owner/console/restore", json={"backup": "x"}, headers=elsewhere).status_code in (401, 403)
    key = run_async(access.create_key("dashboard"))["key"]
    stranger = TestClient(client.app, base_url=f"http://{HOST}")
    # The download of a backup is the client's whole database, so it is in this list too: with an owner API key, with
    # nothing at all, and with a key beside the owner's own cookie, which the key decides.
    paths = (("/api/owner/console/backups", "post"), ("/api/owner/console/restore", "post"),
             ("/api/owner/console/backups/20261026T120000Z-backup.dump", "get"))
    for path, method in paths:
        body = {} if method == "post" else None
        send = lambda who, headers: (getattr(who, method)(path, headers=headers, json=body) if body is not None
                                     else getattr(who, method)(path, headers=headers))
        assert send(stranger, {"Authorization": f"Bearer {key}", **SAME}).status_code == 404   # a key is not the page
        assert send(stranger, SAME).status_code == 401                                        # nor is nothing
        assert send(client, {"Authorization": f"Bearer {key}", **SAME}).status_code == 404     # the key decides


def test_the_backup_name_rule_equals_the_supervisors() -> None:
    from agentogami.hosts import appliance, appliance_backup

    assert console.BACKUP_NAME == appliance._BACKUP_NAME.pattern == appliance_backup.UPGRADE_NAME.pattern
    # The host copies three more of the supervisor's names, so they cannot drift (review minor M2).
    assert console.DATABASE == appliance.DB
    assert console.RUN_DIR_VAR == "APPLIANCE_RUN" and console.DEFAULT_RUN_DIR == "/run/agentogami"
    assert str(appliance.ApplianceSettings.from_env({
        "APPLIANCE_DATA": "/data", "APPLIANCE_AGENT": "/app/agent", "AGENTOGAMI_ENV": "prod",
        "AGENTOGAMI_BIND": "127.0.0.1", "AGENTOGAMI_PORT": "8080"}).run) == console.DEFAULT_RUN_DIR


@postgres
def test_the_second_half_of_the_screens_is_the_owners_alone(app) -> None:
    client, access, ids = app
    key = run_async(access.create_key("dashboard"))["key"]
    stranger = TestClient(client.app, base_url=f"http://{HOST}")
    for path in ("/api/owner/console/knowledge", "/api/owner/console/quality", "/api/owner/console/channels",
                 "/api/owner/console/system"):
        assert stranger.get(path).status_code == 401, path
        assert stranger.get(path, headers={"Authorization": f"Bearer {key}"}).status_code == 404, path
        answer = client.get(path)
        assert answer.status_code == 200, (path, answer.text)
    system = client.get("/api/owner/console/system").json()
    assert system["serving"] is True and system["product"] == "agentogami"
    assert system["agent"] == {"name": None, "title": None}


def test_the_agent_is_named_by_its_page_title_else_the_exports(tmp_path) -> None:
    from agentogami.hosts.delivery import DeliveryConfig

    kernel = SimpleNamespace(spec=SimpleNamespace(name="ws_0f797a5c"), client=SimpleNamespace(root=tmp_path))
    assert console.agent_of(kernel, None) == {"name": "ws_0f797a5c", "title": None}
    (tmp_path / "export-report.json").write_text(json.dumps({"inventory": {"agent_display_name": "Bakery helper"}}))
    assert console.agent_of(kernel, None)["title"] == "Bakery helper"
    titled = DeliveryConfig.model_validate({"widget": {"public_key": "abcdefghijklmnop", "allowed_origins": ["https://a.example"],
                                                       "account": "c1", "session_secret": {"secret": "s"}, "title": "Juniper"}})
    assert console.agent_of(kernel, titled)["title"] == "Juniper"


@postgres
def test_an_erased_runs_events_show_nowhere(seeded) -> None:
    """A run with an erasure receipt is the owner's data being deleted: its timeline is 404 and none of its
    events is in the newest events or the stream (`relay.servable`)."""
    schema, ids = seeded
    p = Plant([])
    p.add(tables.erased_runs, client_id=CLIENT, tenant_id=TENANT, run_id=ids["w1"], workspace_id="ws",
          workspace_owner_subject_id="u", root_run_id=ids["w1"], parent_run_id=None, principal_kind="user",
          principal_subject_digest="d", session_digest="d", status="completed", mode="work", generation=1,
          spec_hash="spec", request_fingerprint="f", provenance_digest="p", run_created_at=ago(hours=3))
    planted_more(schema, p)
    assert read(schema, read_run, ids["w1"], handles) is None
    recent, _ = read(schema, console.recent_events, 500, handles)
    assert recent and ids["w1"] not in {event["run_id"] for event in recent}
    after = read(schema, console.events_after, (datetime.fromtimestamp(0, timezone.utc), "", 0), 500)
    assert after and ids["w1"] not in {row.run_id for row in after}
    # nor its rating in the quality screen (the review's finding 6): w1's "up" leaves the count
    quality = read(schema, console.read_quality, now=NOW, days=2, tz="UTC", handles=handles, tests=None)
    assert quality["ratings"]["up"] == 2
    # and a run of a workspace that is retiring leaves the quality screen too, and its timeline is 404 (the recheck)
    p = Plant([])
    p.add(tables.workspace_lifecycle, client_id=CLIENT, tenant_id=TENANT, workspace_id="ws_gone", owner_subject_id="u",
          revision=1, state="retiring", contract_version=1, custodian_receipts={})
    planted_more(schema, p)

    async def bind():
        engine = schema.engine()
        try:
            async with engine.begin() as conn:
                await conn.execute(tables.runs.update().where(tables.runs.c.run_id == ids["w2"]).values(
                    workspace_id="ws_gone", workspace_owner_subject_id="u"))
        finally:
            await engine.dispose()
    run_async(bind())
    assert read(schema, read_run, ids["w2"], handles) is None
    quality = read(schema, console.read_quality, now=NOW, days=2, tz="UTC", handles=handles, tests=None)
    assert quality["ratings"]["up"] == 1



@postgres
def test_an_hour_the_clock_repeats_is_one_bucket_and_nothing_is_lost(api_db) -> None:  # noqa: F811
    """New York falls back on 2026-11-01 at 06:00 UTC: 01:30 EDT (05:30 UTC) and 01:30 EST (06:30 UTC) are both the
    local hour 01:00, one bucket holding both runs; the 24 hours are 23 local hour labels, and the total is kept."""
    p = Plant([])
    moment = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
    for at in (datetime(2026, 11, 1, 5, 30, tzinfo=timezone.utc), datetime(2026, 11, 1, 6, 30, tzinfo=timezone.utc)):
        run(p, "widget:x:dst1", "completed", at)
    planted_more(api_db, p)
    try:
        body = read(api_db, read_overview, now=moment, hours=24, tz="America/New_York", currency="USD",
                    day_allowance=None, handles=handles)
    finally:
        async def clean():
            engine = api_db.engine()
            try:
                async with engine.begin() as conn:
                    await conn.execute(tables.runs.delete())
            finally:
                await engine.dispose()
        run_async(clean())
    starts = [b["start"] for b in body["activity"]]
    assert len(starts) == len(set(starts)) == 23
    assert next(b for b in body["activity"] if b["start"] == "2026-11-01T01:00:00")["runs"] == 2
    assert body["runs"]["total"] == 2 == sum(b["runs"] for b in body["activity"])


@postgres
def test_the_stream_ends_at_the_hosts_stop_and_says_it_is_alive_when_quiet(seeded, monkeypatch) -> None:
    schema, ids = seeded
    monkeypatch.setattr(console, "STREAM_POLL_S", 0.05)
    monkeypatch.setattr(console, "HEARTBEAT_S", 0.1)

    class Stays:
        async def is_disconnected(self) -> bool:
            return False

    async def go(stop_after_s):
        engine = schema.engine()
        stop = asyncio.Event()
        try:
            kernel = SimpleNamespace(host=SimpleNamespace(units=SqlUnitOfWorkFactory(engine)))
            loop = asyncio.get_running_loop()
            loop.call_later(stop_after_s, stop.set)
            far = (NOW + timedelta(days=1), "", 0)  # after every planted event: a quiet stream
            started = loop.time()
            chunks = [chunk.decode() async for chunk in console._frames(kernel, SCOPE, far, handles, Stays(), stop)]
            return chunks, loop.time() - started
        finally:
            await engine.dispose()

    chunks, took = run_async(go(0.5))
    assert chunks[0] == ": connected\n\n" and ": keepalive\n\n" in chunks
    assert not any(chunk.startswith("id: ") for chunk in chunks)
    assert took < 2.0  # it ends at the stop, within a poll


@postgres
def test_the_channels_count_only_the_owners_live_keys(app) -> None:
    from agentogami.hosts.delivery import DeliveryConfig

    client, access, ids = app
    client.app.state.delivery = DeliveryConfig.model_validate({"openai": True})
    made = [run_async(access.create_key(f"k{n}")) for n in range(2)]
    run_async(access.revoke_key(made[0]["id"]))
    assert client.get("/api/owner/console/channels").json()["api"]["owner_keys"] == 1


@postgres
def test_a_backup_the_volume_has_no_room_for_is_its_own_answer(app, tmp_path, monkeypatch) -> None:
    """A full volume is the owner's to fix — the system screen shows the free space — so it is not told as "could not
    be made" (500) or "wait" (409): 507 is its own answer, and the page says what to do about it."""
    from agentogami.hosts import appliance_backup

    client, access, ids = app
    data = tmp_path / "volume"
    (data / "backups").mkdir(parents=True)

    def no_room(*args, **kwargs):
        assert kwargs.get("database_bytes"), "the room the dump needs is measured before it is started"
        raise appliance_backup.BackupNoRoom("there is not enough room left on the volume for a backup")

    monkeypatch.setattr(appliance_backup, "make_backup", no_room)
    client = _with_volume(client, access, data, dump=lambda args, timeout=None: (0, ""))
    assert client.post("/api/owner/console/backups", headers=SAME).status_code == 507


@postgres
def test_a_restore_is_not_asked_for_while_a_backup_is_being_written(app, tmp_path) -> None:
    """The restart a restore asks for would kill the `pg_dump` that is running and orphan its half-written file, which
    is the size of a database. The owner is told to ask again in a moment, and nothing is written."""
    import httpx

    client, access, ids = app
    data = tmp_path / "volume"
    (data / "backups").mkdir(parents=True)
    (data / "backups" / "20261026T120000Z-backup.dump").write_bytes(b"PGDMP")
    web = _volume_app(client, data, access, stop=asyncio.Event())

    async def while_backing_up():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web), base_url=f"http://{HOST}") as http:
            assert (await http.post("/api/owner/login", json={"passphrase": "a long owner passphrase"},
                                    headers=SAME)).status_code == 200
            async with console._backing_up:          # the lock the backup route holds while `pg_dump` runs
                return await http.post("/api/owner/console/restore",
                                       json={"backup": "20261026T120000Z-backup.dump"}, headers=SAME)

    answer = run_async(while_backing_up())
    assert answer.status_code == 409 and "backup is being made" in answer.json()["detail"]
    assert not (data / "config" / "restore.json").exists()


# --- people, the owner's flag and the raised-answers file ------------------------------------------------------

PERSONAL_Q = "Hi, my name is Sara Ahmadi. Where is order 18? Mail sara.ahmadi@example.com or call +98 912 345 6789."
PERSONAL_A = "Dear Sara, your order ships Monday; we will call 0912-345-6789."
LEAKS = ("Sara", "Ahmadi", "sara.ahmadi", "example.com", "912 345", "345-6789")


def visitor_run(plant, session_id, subject, at, *, status="completed", question="hello", answer=None):
    run_id = run(plant, session_id, status, at)
    values = plant.rows[-1][1]
    values.update(principal={"kind": "user", "subject_id": subject}, input=question, result=answer)
    return run_id


@postgres
def test_people_counts_each_visitor_once_and_never_the_owner(seeded) -> None:
    schema, ids = seeded
    p = Plant([])
    visitor_run(p, "widget:v1:0001", "visitor:aaa", ago(hours=2))
    visitor_run(p, "widget:v1:0002", "visitor:aaa", ago(hours=1))      # the same visitor, a second conversation
    visitor_run(p, "widget:v2:0001", "visitor:bbb", ago(hours=1))
    visitor_run(p, "oai-key1", "key:k1", ago(minutes=20))             # one API key is one caller
    visitor_run(p, "owner-chat-2", "owner", ago(minutes=5))           # the owner's own chat is no visitor
    visitor_run(p, "widget:v3:0001", "visitor:ccc", ago(hours=30))   # outside the window
    planted_more(schema, p)
    body = read(schema, read_overview, now=NOW, hours=24, tz="UTC", currency="USD", day_allowance=None, handles=handles)
    assert body["people"] == 3


@postgres
def test_the_owner_flags_an_answer_with_the_right_answer_and_it_is_exported_redacted(app) -> None:
    client, access, ids = app
    plant = Plant([])
    asked = visitor_run(plant, "widget:v9:0001", "visitor:zzz", ago(minutes=40), question=PERSONAL_Q, answer=PERSONAL_A)
    rated = visitor_run(plant, "widget:v9:0001", "visitor:zzz", ago(minutes=35), question="And the price?",
                        answer="It costs 12 dollars.")
    working = visitor_run(plant, "widget:v9:0001", "visitor:zzz", ago(minutes=1), status="running")
    plant.add(feedback, client_id=CLIENT, tenant_id=TENANT, feedback_id="fb_" + uuid4().hex, run_id=rated, spec_hash="spec",
              subject_id="visitor:zzz", giver_kind="end_user", rating="down", comment="Wrong, ask John Smith at js@example.com",
              state="new", created_at=ago(minutes=30), updated_at=ago(minutes=30))
    schema = client.app.state.schema
    planted_more(schema, plant)
    flag = lambda body, headers=SAME: client.post("/api/owner/console/flag", json=body, headers=headers)
    assert flag({"run_id": working}).status_code == 409, "an answer that is not finished is not flagged"
    assert flag({"run_id": "run_nowhere"}).status_code == 404
    assert flag({"run_id": ids["w1"], "rating": "up"}).status_code == 422
    assert flag({"run_id": asked, "right_answer": "x" * 2_001}).status_code == 422
    assert flag({"run_id": asked, "right_answer": "It ships Tuesday."}, headers={"Origin": "https://evil.example"}).status_code in (401, 403)
    made = flag({"run_id": asked, "right_answer": "It ships Monday, Sara; call sara.ahmadi@example.com."})
    assert made.status_code == 201, made.text
    again = flag({"run_id": asked, "right_answer": "It ships Tuesday."})       # a changed mind replaces the right answer
    assert again.status_code == 201
    preview = client.get("/api/owner/console/flags").json()
    by_id = {item["id"]: item for item in preview["items"]}
    assert set(by_id) >= {asked, rated} and working not in by_id
    assert by_id[asked]["rating"] == "flag" and by_id[asked]["right_answer"] == "It ships Tuesday."
    assert by_id[rated]["rating"] == "down" and by_id[rated]["right_answer"] is None
    exported = client.get("/api/owner/console/flags.jsonl")
    assert exported.status_code == 200 and exported.headers["content-disposition"].startswith('attachment; filename="raised-answers-')
    text = exported.text
    for leak in LEAKS + ("John", "Smith", "js@example.com"):
        assert leak not in text and leak not in json.dumps(preview), leak
    from agentogami.capabilities.quality.raised_file import read_file
    lines = {line.id: line for line in read_file(text)}
    assert lines[asked].right_answer == "It ships Tuesday." and lines[asked].rating == "flag"
    assert "[email]" in lines[asked].question and "[name]" in lines[asked].question and "[phone]" in lines[asked].answer
    assert lines[rated].comment.startswith("Wrong") and lines[rated].rating == "down"


@postgres
def test_the_flag_and_the_file_are_the_owners_alone(app) -> None:
    client, access, ids = app
    key = run_async(access.create_key("dashboard"))["key"]
    stranger = TestClient(client.app, base_url=f"http://{HOST}")
    for path in ("/api/owner/console/flags", "/api/owner/console/flags.jsonl"):
        assert stranger.get(path).status_code == 401
        assert stranger.get(path, headers={"Authorization": f"Bearer {key}"}).status_code == 404
    body = {"run_id": ids["w1"], "right_answer": "Monday."}
    assert stranger.post("/api/owner/console/flag", json=body, headers=SAME).status_code == 401
    assert stranger.post("/api/owner/console/flag", json=body, headers={"Authorization": f"Bearer {key}", **SAME}).status_code == 404
    assert stranger.post("/api/owner/console/flag", json=body, headers={"Authorization": "Bearer aks_widget-visitor", **SAME}).status_code == 404


@postgres
def test_the_tools_screen_lists_the_connection_keys_and_which_the_owner_entered(app, tmp_path) -> None:
    """The console says which connection keys the agent needs (the same list as the runbook's) and which are entered,
    read from the owner's own credential cards; with no store to ask, whether one is entered is unknown, never a guess."""
    client, _access, _ids = app
    folder = tmp_path / "served"
    folder.mkdir()
    (folder / "export-report.json").write_text(json.dumps({"inventory": {
        "woocommerce": {"shop": "https://shop.example", "credential_refs": ["woo-key", "woo-secret"]}}}))
    client.app.state.kernel.client.root = folder
    client.app.state.kernel.client.env = "prod"
    assert [(key["ref"], key["entered"]) for key in client.get("/api/owner/console/tools").json()["connections"]] == [
        ("woo-key", None), ("woo-secret", None)]

    class Cards:
        async def list(self, actor):
            assert actor.subject_id == owner_access.OWNER_USER, "the owner's own cards"
            return [{"ref": "woo-key", "kind": "http"}]

    client.app.state.credentials = Cards()
    connections = client.get("/api/owner/console/tools").json()["connections"]
    assert [(key["ref"], key["purpose"], key["entered"]) for key in connections] == [
        ("woo-key", "shop", True), ("woo-secret", "shop", False)]
