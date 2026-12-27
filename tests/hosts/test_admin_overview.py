"""The operator's Overview page (`hosts/admin_overview.py`, `GET /api/admin/overview?days=7|30`): the numbers, the access rules and what the
answer must never hold.

The numbers are checked against a set planted with SQL at fixed times around `NOW`, with values chosen so each number has one right
answer worked out here by hand: other clients' rows, rows one second outside the window, a hold nobody settled, a call in another
currency, a call that failed before it was paid, and a run whose events were erased. The access rules run on the real host with the
People page's harness: a request with no credential, a signed-in person who is not an operator, a client token, another account's
operator, a team builder and a team member each get the admin area's refusal and no numbers; the answer holds account ids and
counts, never a prompt, a message, a name or an address.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import insert, text
from test_admin_people import BOSS, GOOGLE_SECRET, PLANTED, RITA, SAFE, people_client, run, served
from test_api import ALICE, CAROL, OPS, TOKENS, api_db, no_network  # noqa: F401 (fixtures)

from agentogami.contracts import Scope
from agentogami.hosts import admin_overview
from agentogami.hosts.admin_overview import OverviewCache, read_overview, spool_view
from agentogami.hosts.golive_spool import DEPLOYER_FILE, STATE
from agentogami.hosts.usage_ledger import usage_daily_rollups
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.testing.db import PgSchema, run_async

pytestmark = [pytest.mark.usefixtures("studio_on_a_non_brain_client")]

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
CLIENT = "c1"
TENANT_A, TENANT_B, TENANT_C, TENANT_D = "u-aaaa", "u-bbbb", "u-cccc", "u-dddd"
OTHER_CLIENT = "c2"
PRIVATE_TEXT = "the customer's card number is 4111 1111 1111 1111"
PRIVATE_EMAIL = "someone.private@example.net"
GPT, SONNET, EMBED = "gpt-4.1", "claude-sonnet-4", "text-embedding-3-small"


def ago(**delta) -> datetime:
    return NOW - timedelta(**delta)


class Plant:
    def __init__(self) -> None:
        self.rows: list = []

    def add(self, table, **values) -> None:
        self.rows.append((table, values))


def a_run(p: Plant, status: str, at: datetime, *, tenant: str, client: str = CLIENT, root: str | None = None,
          limit_reason: str | None = None, stop_reason: str | None = None) -> str:
    run_id = "run_" + uuid4().hex[:12]
    p.add(tables.runs, client_id=client, tenant_id=tenant, run_id=run_id, session_id="s-" + run_id, root_run_id=root or run_id,
          parent_run_id=root, status=status, limit_reason=limit_reason, stop_reason=stop_reason, spec_hash="spec",
          core_release="0.2.0", principal={"kind": "user"}, scope={}, deadline=at + timedelta(hours=1), policy_revision=1,
          input=PRIVATE_TEXT, result=None, active_time_s=1.0, cancel_requested=False, generation=1, revision=1,
          resume_requested=False, policy_denials=0, created_at=at)
    return run_id


_seq: dict[str, int] = {}


def a_call(p: Plant, run_id: str, at: datetime, *, tenant: str, client: str = CLIENT, purpose: str = "main", role: str | None = "main",
           model: str | None = GPT, actual: int = 1_000, held: bool = False, currency: str = "USD", usage: dict | None = None,
           timing: dict | None = None, settled_zero: str | None = None) -> str:
    attempt = "att_" + uuid4().hex[:12]
    p.add(tables.reservations, client_id=client, tenant_id=tenant, attempt_id=attempt, run_id=run_id, root_run_id=run_id,
          segment_id="seg", generation=1, purpose=purpose, role=role, model=model, currency=currency, bound=actual * 10,
          held=actual * 10 if held else 0, actual=None if held else actual, scopes=[],
          status="held" if held else "settled", created_at=at)
    if not held:
        _seq[run_id] = _seq.get(run_id, 0) + 1
        payload = {"bound": actual * 10, "actual": actual, "currency": currency, "note": PRIVATE_TEXT,
                   **({} if usage is None else {"usage": usage}), **({} if timing is None else {"timing": timing}),
                   **({} if settled_zero is None else {"settled_zero": settled_zero})}
        p.add(tables.outbox_events, client_id=client, tenant_id=tenant, event_id="ev_" + uuid4().hex, schema_version=1,
              seq=_seq[run_id], ts=at + timedelta(seconds=1), type="attempt.settled", session_id="s-" + run_id, run_id=run_id,
              segment_id="seg", root_run_id=run_id, parent_run_id=None, op_id=None, attempt_id=attempt, payload=payload,
              exported_at=at + timedelta(seconds=2), created_at=at + timedelta(seconds=1))
    return attempt


def tokens(input_tokens: int, output: int, read: int = 0, write: int = 0) -> dict:
    return {"input_tokens": input_tokens, "output_tokens": output, "cache_read_tokens": read, "cache_write_tokens": write}


def planted() -> Plant:
    p = Plant()
    # Root runs. In the 7 days from 2026-12-04 00:00 UTC: r1 r2 (completed), r3 (failed), r4 (limit: budget), r5 (running),
    # r6 (limit: active_time, 30 h ago), r8 (waiting for an approval), r9 (completed on 12-08). Out of 7 days, in 30: r7, r10.
    r1 = a_run(p, "completed", ago(hours=3), tenant=TENANT_A)
    r2 = a_run(p, "completed", ago(hours=2), tenant=TENANT_A)
    r3 = a_run(p, "failed", ago(hours=1), tenant=TENANT_B)
    r4 = a_run(p, "limit_reached", ago(minutes=30), tenant=TENANT_B, limit_reason="budget")
    r5 = a_run(p, "running", ago(minutes=10), tenant=TENANT_C)
    r6 = a_run(p, "limit_reached", ago(hours=30), tenant=TENANT_C, limit_reason="active_time")
    a_run(p, "completed", datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc), tenant=TENANT_A)                    # r7
    a_run(p, "waiting_approval", ago(minutes=20), tenant=TENANT_A)                                                # r8
    r9 = a_run(p, "completed", datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc), tenant=TENANT_A)
    a_run(p, "completed", datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc), tenant=TENANT_D)                    # r10
    a_run(p, "completed", ago(hours=3, minutes=-1), tenant=TENANT_A, root=r1)                                    # a child: not a root
    a_run(p, "running", ago(days=40), tenant=TENANT_D)                                                            # in flight 40 days ago: out of reach
    a_run(p, "failed", ago(hours=1), tenant=TENANT_A, client=OTHER_CLIENT)                                        # another client's
    # Model calls today (UTC day 2026-12-10).
    a_call(p, r1, ago(hours=3), tenant=TENANT_A, actual=4_000, usage=tokens(1_000, 200, read=600, write=100),
           timing={"first_event_ms": 100, "first_word_ms": 600, "total_ms": 790})
    a_call(p, r1, ago(hours=3, minutes=-1), tenant=TENANT_A, purpose="retry", actual=1_000, usage=tokens(300, 50))
    a_call(p, r2, ago(hours=2), tenant=TENANT_A, actual=3_000, usage=tokens(800, 300, read=500),
           timing={"first_event_ms": 80, "first_word_ms": 200, "total_ms": 590})
    a_call(p, r3, ago(hours=1), tenant=TENANT_B, purpose="fallback", model=SONNET, actual=500, usage=tokens(100, 0),
           timing={"first_event_ms": 900, "first_word_ms": 1_000, "total_ms": 2_000})
    a_call(p, r4, ago(minutes=30), tenant=TENANT_B, model=SONNET, actual=6_000, usage=tokens(2_000, 400),
           timing={"first_event_ms": 1_500, "first_word_ms": 2_000, "total_ms": 3_000})
    a_call(p, r5, ago(minutes=10), tenant=TENANT_C, actual=300, held=True)                       # in flight and fresh: not a failure
    a_call(p, r5, ago(hours=4), tenant=TENANT_C, actual=300, held=True)                          # held for hours: unsettled, a failure
    a_call(p, r2, ago(hours=2, minutes=-1), tenant=TENANT_A, actual=0, settled_zero="connect_failed")   # failed before it was paid
    a_call(p, r1, ago(hours=3), tenant=TENANT_A, role="embedding", model=EMBED, actual=10, usage=tokens(100, 0))   # spend, not a model call
    a_call(p, r1, ago(hours=3), tenant=TENANT_A, actual=777, currency="EUR", usage=tokens(10, 1))        # never summed into USD
    a_call(p, r1, ago(hours=3), tenant=TENANT_A, purpose="tool", role=None, model=None, actual=250)      # a paid tool: spend, no model
    a_call(p, r1, ago(hours=3), tenant=TENANT_A, purpose="child", role=None, model=None, actual=0)       # a child allowance
    # Yesterday (12-09) and 12-08.
    a_call(p, r6, ago(hours=30), tenant=TENANT_C, model=SONNET, actual=9_000, usage=tokens(9_000, 900),
           timing={"first_event_ms": 5, "first_word_ms": 650, "total_ms": 690})
    a_call(p, r9, datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc), tenant=TENANT_A, actual=2_000, usage=tokens(500, 100))
    # The window's first and last-but-one instants: 12-04 00:00:00 is in, 12-03 23:59:59 is out (of 7 days).
    a_call(p, r9, datetime(2026, 12, 4, 0, 0, 0, tzinfo=timezone.utc), tenant=TENANT_A, actual=100, usage=tokens(10, 1))
    a_call(p, r9, datetime(2026, 12, 3, 23, 59, 59, tzinfo=timezone.utc), tenant=TENANT_A, actual=700, usage=tokens(70, 7))
    # In 30 days only.
    a_call(p, r9, datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc), tenant=TENANT_A, actual=5_000, usage=tokens(1_000, 100))
    # Another client's call: never counted.
    other = a_run(p, "completed", ago(hours=1), tenant="u-zzzz", client=OTHER_CLIENT)
    a_call(p, other, ago(hours=1), tenant="u-zzzz", client=OTHER_CLIENT, actual=99_999, usage=tokens(99_999, 9))
    # The rollups (live agents on the platform's account included), one row too old and one of another client.
    for day, category, attempts, input_tokens, output_tokens, client in (
            (date(2026, 12, 10), "brain_eval", 50, 1_000, 200, CLIENT), (date(2026, 12, 9), "agent_llm", 30, 500, 100, CLIENT),
            (date(2026, 12, 8), "embedding", 10, 200, 0, CLIENT), (date(2026, 12, 1), "brain_eval", 99, 9_999, 0, CLIENT),
            (date(2026, 12, 10), "rerank", 7, 0, 0, OTHER_CLIENT)):
        p.add(usage_daily_rollups, client_id=client, tenant_id=TENANT_A, workspace_id="ws_000000000001", day_utc=day, category=category,
              provider_id="openai", model_id=GPT, billing_mode="managed", run_count=1, attempt_count=attempts,
              input_tokens=input_tokens, output_tokens=output_tokens, cache_read_tokens=0, cache_write_tokens=0, unit_count=0,
              credits_billed=0, est_provider_cost_micros=None)
    # Accounts: three sign-ups in the 7 days (two of them open sign-ups) and one older. Names and addresses must never show.
    for email, account, by, at in (("a@example.net", TENANT_A, "open-signup", ago(days=1)), ("b@example.net", TENANT_B, "open-signup", ago(days=3)),
                                   (PRIVATE_EMAIL, TENANT_C, "boss", ago(hours=5)), ("old@example.net", TENANT_D, "boss", ago(days=9))):
        p.add(tables.google_invites, client_id=CLIENT, tenant_id="*", email=email, account=account, admin=False, invited_by=by,
              invited_at=at, created_at=at)
    # Today's day rows of the people. A: 80% of 10,000 exactly (counts), B: one micro under (does not), C: 95% (counts); B's row of
    # yesterday was full (a past day never counts); the deployment's own row is not an account's.
    for tenant, subject, period, settled in ((TENANT_A, "u1", "2026-12-10", 8_000), (TENANT_B, "u2", "2026-12-10", 7_999),
                                            (TENANT_C, "u3", "2026-12-10", 9_500), (TENANT_B, "u2", "2026-12-09", 10_000)):
        p.add(tables.budget_scopes, client_id=CLIENT, tenant_id=tenant, kind="principal", key=json.dumps([tenant, subject]),
              period=period, currency="USD", allowance=10_000, settled=settled, held=0, model_requests=1, tool_calls=0)
    p.add(tables.budget_scopes, client_id=CLIENT, tenant_id="*", kind="deployment", key=CLIENT, period="2026-12-10",
          currency="USD", allowance=10_000, settled=10_000, held=0, model_requests=1, tool_calls=0)
    return p


async def insert_rows(engine, plant: Plant) -> None:
    async with engine.begin() as conn:
        for table, values in plant.rows:
            await conn.execute(insert(table).values(**values))


async def wipe(engine) -> None:
    async with engine.begin() as conn:
        for table in (tables.outbox_events, tables.reservations, tables.runs, tables.google_invites, tables.budget_scopes,
                      usage_daily_rollups):
            await conn.execute(table.delete())


@pytest.fixture
def seeded(api_db: PgSchema):
    async def go():
        engine = api_db.engine()
        try:
            await wipe(engine)
            await insert_rows(engine, planted())
        finally:
            await engine.dispose()

    run_async(go())
    yield api_db
    run_async(_clean(api_db))


async def _clean(schema: PgSchema) -> None:
    engine = schema.engine()
    try:
        await wipe(engine)
    finally:
        await engine.dispose()


def read(schema: PgSchema, *, days: int = 7, now: datetime = NOW, currency: str | None = "USD") -> dict:
    async def go():
        engine = schema.engine()
        try:
            async with SqlUnitOfWorkFactory(engine)(Scope.system(CLIENT)) as uow:
                return await read_overview(uow.session, uow.scope, now=now, days=days, currency=currency)
        finally:
            await engine.dispose()

    return run_async(go())


# --- the numbers ------------------------------------------------------------------------------------------------------------------

@pytest.mark.postgres
def test_each_number_of_the_seven_day_overview_equals_the_recount_of_the_planted_set(seeded) -> None:
    body = read(seeded)
    assert body["window"] == {"since": "2026-12-04T00:00:00+00:00", "until": NOW.isoformat(), "days": 7}
    # Root runs from 12-04 00:00: r1 r2 r3 r4 r5 r6 r8 r9. The child, r7, r10, r5's 40-day-old twin and the other client's are not.
    assert body["runs"]["total"] == 8
    assert (body["runs"]["failed"], body["runs"]["failed_24h"]) == (1, 1)
    assert (body["runs"]["limited"], body["runs"]["limited_24h"]) == (2, 1)   # r6 is 30 h old: in the week, not in the day
    assert body["runs"]["limited_by_reason"] == {"budget": 1, "active_time": 1}
    # Not finished now: r5 and r8 (the 40-day-old run is beyond the 30 days the page looks back).
    assert body["runs"]["in_flight"] == 2
    # Spend, USD, settled, by UTC day then model; the embedding and the paid tool are spend with no chat model.
    assert body["spend"]["currency"] == "USD" and body["spend"]["other_currencies"] == ["EUR"]
    daily = {d["day"]: d for d in body["spend"]["daily"]}
    assert list(daily) == [f"2026-12-{day:02d}" for day in range(4, 11)]
    assert daily["2026-12-10"]["cost"] == 4_000 + 1_000 + 3_000 + 500 + 6_000 + 10 + 250
    assert {(m["model"], m["cost"]) for m in daily["2026-12-10"]["by_model"]} == {
        (GPT, 8_000), (SONNET, 6_500), (EMBED, 10), (None, 250)}
    assert daily["2026-12-09"]["by_model"] == [{"model": SONNET, "cost": 9_000}]
    assert daily["2026-12-08"]["cost"] == 2_000 and daily["2026-12-04"]["cost"] == 100   # 12-04 00:00:00 is in
    assert daily["2026-12-05"]["cost"] == 0 and daily["2026-12-05"]["by_model"] == []
    assert body["spend"]["total"] == 25_860          # 12-03 23:59:59 (700) and 12-02 (5,000) are out of seven days
    # Cache reads are 1,100 of the 13,720 input tokens of the chat calls (the embedding's 100 are not chat).
    assert body["spend"]["input_tokens"] == 1_000 + 300 + 800 + 100 + 2_000 + 9_000 + 10 + 500 + 10
    assert body["spend"]["cache_read_tokens"] == 1_100
    assert body["spend"]["cache_read_share"] == round(1_100 / 13_720, 4)
    # Where it went (rollups from 12-04): tokens are input plus output.
    assert body["parts"] == [{"category": "brain_eval", "attempts": 50, "tokens": 1_200},
                             {"category": "agent_llm", "attempts": 30, "tokens": 600},
                             {"category": "embedding", "attempts": 10, "tokens": 200}]
    models = {m["model"]: m for m in body["models"]}
    assert [m["model"] for m in body["models"]] == [GPT, SONNET]   # the embedding model is not a chat model; most calls first
    # gpt: c1 c2 c3 the fresh hold, the old hold, the free failure, the EUR call, 12-08 and 12-04 = 9 calls; two failed (old hold, connect_failed).
    assert models[GPT]["calls"] == 9 and models[GPT]["failed"] == 2 and models[GPT]["fallback"] == 0
    assert models[GPT]["first_word_ms"] == {"p50": 400, "p95": 580}    # 600 and 200
    assert models[GPT]["total_ms"] == {"p50": 690, "p95": 780}          # 790 and 590
    # sonnet: the fallback call, 6,000 and the 9,000 of 12-09.
    assert models[SONNET]["calls"] == 3 and models[SONNET]["failed"] == 0 and models[SONNET]["fallback"] == 1
    assert models[SONNET]["first_word_ms"] == {"p50": 1_000, "p95": 1_900}   # 650, 1000, 2000
    assert models[SONNET]["total_ms"] == {"p50": 2_000, "p95": 2_900}        # 690, 2000, 3000
    accounts = body["accounts"]
    assert (accounts["new"], accounts["open_signup"]) == (3, 2)
    assert accounts["active"] == 3                       # A, B and C had a root run in the week; D's was in November
    assert accounts["near_cap"] == 2                     # A (exactly 80%) and C; not B (one micro under) and not a past day or the deployment row
    assert accounts["top"] == [{"account": TENANT_A, "spend": 10_360}, {"account": TENANT_C, "spend": 9_000},
                               {"account": TENANT_B, "spend": 6_500}]


@pytest.mark.postgres
def test_the_thirty_day_overview_adds_the_older_rows_and_only_those(seeded) -> None:
    body = read(seeded, days=30)
    assert body["window"]["since"] == "2026-11-11T00:00:00+00:00"
    assert len(body["spend"]["daily"]) == 30
    assert body["spend"]["total"] == 25_860 + 700 + 5_000
    assert body["runs"]["total"] == 8 + 2            # r7 and r10
    assert body["accounts"]["active"] == 4 and body["accounts"]["new"] == 4
    assert {p["category"]: p["attempts"] for p in body["parts"]}["brain_eval"] == 50 + 99
    assert {m["model"]: m["calls"] for m in body["models"]}[GPT] == 9 + 2


@pytest.mark.postgres
def test_an_erased_runs_events_are_gone_but_its_spend_and_calls_stay(seeded) -> None:
    before = read(seeded)

    async def erase_every_event() -> None:
        engine = seeded.engine()
        try:
            async with engine.begin() as conn:
                await conn.execute(tables.outbox_events.delete())
        finally:
            await engine.dispose()

    run_async(erase_every_event())
    after = read(seeded)
    assert after["spend"]["total"] == before["spend"]["total"] and after["spend"]["daily"] == before["spend"]["daily"]
    assert {m["model"]: m["calls"] for m in after["models"]} == {m["model"]: m["calls"] for m in before["models"]}
    assert after["accounts"]["top"] == before["accounts"]["top"]
    assert after["models"][0]["first_word_ms"] == {"p50": None, "p95": None}      # the timings went with the events, nothing is invented


@pytest.mark.postgres
def test_an_empty_deployment_reads_as_zeros_and_empty_lists(api_db) -> None:
    run_async(_clean(api_db))
    body = read(api_db)
    assert body["runs"]["total"] == 0 and body["runs"]["in_flight"] == 0 and body["models"] == [] and body["parts"] == []
    assert body["spend"]["total"] == 0 and body["spend"]["cache_read_share"] is None
    assert len(body["spend"]["daily"]) == 7 and body["accounts"] == {"new": 0, "open_signup": 0, "active": 0, "near_cap": 0, "stopped": 0,
                                                                                                    "unpaid": {"active": 0, "spent": 0}, "top": []}


@pytest.mark.postgres
def test_the_answer_holds_no_prompt_message_address_or_secret_of_anyone(seeded) -> None:
    text_ = json.dumps(read(seeded) | {"thirty": read(seeded, days=30)})
    for private in (PRIVATE_TEXT, "4111", PRIVATE_EMAIL, "example.net", "att_", "run_", "session", "s-run"):
        assert private not in text_, private


# --- the same numbers cost a fixed number of queries ---------------------------------------------------------------------------


@pytest.mark.postgres
def test_the_overview_reads_with_a_handful_of_bounded_queries(seeded) -> None:
    """Each query is bounded by the window; the count is pinned so a page does not grow a query per agent or per account."""
    seen: list[str] = []

    async def go():
        from sqlalchemy import event

        engine = seeded.engine()
        try:
            event.listen(engine.sync_engine, "before_cursor_execute", lambda conn, cur, stmt, *a: seen.append(stmt))
            async with SqlUnitOfWorkFactory(engine)(Scope.system(CLIENT)) as uow:
                await read_overview(uow.session, uow.scope, now=NOW, days=7, currency="USD")
        finally:
            await engine.dispose()

    run_async(go())
    selects = [s for s in seen if s.lstrip().upper().startswith("SELECT")]
    assert 6 <= len(selects) <= 12, len(selects)
    assert all("created_at" in s or "day_utc" in s or "invited_at" in s or "period" in s for s in selects)   # none reads a table whole


# --- the cache ---------------------------------------------------------------------------------------------------------------


def test_the_cache_answers_a_second_call_without_asking_again_until_it_is_stale() -> None:
    now = [100.0]
    asked: list[tuple] = []

    async def make(key):
        asked.append(key)
        return {"n": len(asked)}

    cache = OverviewCache(ttl_s=60, clock=lambda: now[0])

    async def scenario():
        first = await cache.get(("c1", 7), lambda: make(("c1", 7)))
        again = await cache.get(("c1", 7), lambda: make(("c1", 7)))
        other = await cache.get(("c1", 30), lambda: make(("c1", 30)))
        now[0] += 59
        within = await cache.get(("c1", 7), lambda: make(("c1", 7)))
        now[0] += 2
        later = await cache.get(("c1", 7), lambda: make(("c1", 7)))
        return first, again, other, within, later

    first, again, other, within, later = asyncio.run(scenario())
    assert first == again == within == {"n": 1} and other == {"n": 2} and later == {"n": 3}
    assert asked == [("c1", 7), ("c1", 30), ("c1", 7)]


def test_a_failed_read_is_not_cached() -> None:
    cache = OverviewCache(ttl_s=60, clock=lambda: 0.0)
    calls: list[int] = []

    async def make():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("the database is away")
        return {"ok": True}

    async def scenario():
        with pytest.raises(RuntimeError):
            await cache.get("k", make)
        return await cache.get("k", make)

    assert asyncio.run(scenario()) == {"ok": True} and len(calls) == 2


def test_concurrent_first_calls_make_one_read() -> None:
    cache = OverviewCache(ttl_s=60, clock=lambda: 0.0)
    calls: list[int] = []

    async def make():
        calls.append(1)
        await asyncio.sleep(0.01)
        return {"n": len(calls)}

    async def scenario():
        return await asyncio.gather(*(cache.get("k", make) for _ in range(5)))

    assert asyncio.run(scenario()) == [{"n": 1}] * 5 and len(calls) == 1


# --- the deployer's side -----------------------------------------------------------------------------------------------------


def beat(spool: Path, **fields) -> None:
    state = spool / STATE
    state.mkdir(parents=True, exist_ok=True)
    (state / DEPLOYER_FILE).write_text(json.dumps({"schema": 1, "updated_at": datetime.now(timezone.utc).isoformat(), **fields}))


def serve_state(spool: Path, number: int, status: str, kind: str = "serve", serving: bool = False) -> None:
    wid = f"ws_{number:012x}"
    now = datetime.now(timezone.utc).isoformat()
    (spool / STATE / f"{wid}.json").write_text(json.dumps({
        "schema": 1, "workspace_id": wid, "request_id": f"gl-{number:032x}", "kind": kind, "status": status,
        "spec_ref": {"client_id": CLIENT, "name": "agent", "version": "1", "spec_hash": "h" * 8}, "updated_at": now,
        **({"serving": {"client_id": CLIENT, "name": "agent", "version": "0", "spec_hash": "g" * 8}} if serving else {})}))


def test_no_spool_means_no_deployer_and_no_live_count(tmp_path) -> None:
    assert spool_view(None) == {"deployer": "none", "live_agents": None, "capacity": None}


def test_a_live_deployer_reports_its_live_agents_and_the_smaller_room(tmp_path) -> None:
    beat(tmp_path, capacity={"ports": 40, "blocks": 2048})
    for number, status in ((1, "live"), (2, "live"), (3, "failed"), (4, "starting"), (5, "stopped")):
        serve_state(tmp_path, number, status)
    serve_state(tmp_path, 6, "failed", serving=True)      # a newer version did not go live; the one before it answers
    (tmp_path / STATE / "ws_00000000ffff.route.json").write_text("{}")      # not a state
    (tmp_path / STATE / "notes.json").write_text("{}")
    (tmp_path / STATE / "ws_000000000009.json").write_text("not json")      # an unreadable one is not live
    view = spool_view(tmp_path)
    assert view["deployer"] == "up" and view["live_agents"] == 3
    assert view["capacity"] == {"ports": 40, "blocks": 2048, "slots": 40}


def test_an_old_heartbeat_has_no_capacity_and_a_stale_one_is_down(tmp_path) -> None:
    beat(tmp_path)
    assert spool_view(tmp_path)["capacity"] is None and spool_view(tmp_path)["deployer"] == "up"
    beat(tmp_path, capacity={"ports": "many", "blocks": 5})                    # a malformed field is no capacity, never an error
    assert spool_view(tmp_path)["capacity"] is None
    (tmp_path / STATE / DEPLOYER_FILE).write_text(json.dumps({"schema": 1, "updated_at": (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()}))
    assert spool_view(tmp_path)["deployer"] == "down"


def test_a_spool_with_more_states_than_the_scan_limit_stays_bounded(tmp_path, monkeypatch) -> None:
    beat(tmp_path)
    monkeypatch.setattr(admin_overview, "LIVE_SCAN_MAX", 3)
    for number in range(1, 9):
        serve_state(tmp_path, number, "live")
    assert spool_view(tmp_path)["live_agents"] == 3


# --- who may reach it ---------------------------------------------------------------------------------------------------------

OVERVIEW = "/api/admin/overview"


@pytest.mark.postgres
def test_everyone_but_the_deployments_operator_gets_the_admin_areas_refusal_and_no_number(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("overview")
    root = people_client(tmp)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            rita = await api.browser(RITA["email"])          # a Google person who is not an admin
            absent = await api.client.get("/api/admin/not-a-route", headers=ALICE)
            for name, who in (("alice (a client token)", {"headers": ALICE}), ("carol (operator of another account)", {"headers": CAROL}),
                              ("rita (Google, not admin)", {"client": rita, "headers": SAFE})):
                client = who.get("client", api.client)
                for query in ("", "?days=7", "?days=30"):
                    answer = await client.get(OVERVIEW + query, headers=who["headers"])
                    assert answer.status_code == 404 and answer.content == absent.content, (name, query, answer.text)
            nobody = await api.client.get(OVERVIEW)
            assert nobody.status_code == 401 and "spend" not in nobody.text

    run(root, scenario())


@pytest.mark.postgres
def test_the_operator_token_and_a_google_admin_read_it_and_only_the_two_windows_are_accepted(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("overview")
    root = people_client(tmp)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            boss = await api.browser(BOSS["email"])
            for client, headers in ((api.client, OPS), (boss, SAFE)):
                answer = await client.get(OVERVIEW, headers=headers)
                assert answer.status_code == 200, answer.text
                body = answer.json()
                assert body["window"]["days"] == 7 and set(body) == {"window", "now", "runs", "spend", "parts", "models", "accounts"}
                assert answer.headers["cache-control"] == "no-store"
                assert (await client.get(OVERVIEW + "?days=30", headers=headers)).json()["window"]["days"] == 30
                for bad in ("0", "1", "8", "31", "365", "-7", "7.0", "seven", "", "7;30", "7%20", "99999999999999999999"):
                    refused = await client.get(OVERVIEW + "?days=" + bad, headers=headers)
                    assert refused.status_code == 422 and refused.json()["code"] == "days", (bad, refused.text)
                    assert set(refused.json()) == {"detail", "code"}
            now = (await api.client.get(OVERVIEW, headers=OPS)).json()["now"]
            assert set(now) >= {"healthy", "version", "deployer", "live_agents", "capacity", "keys_missing", "google_signin"}
            assert now["deployer"] == "none" and now["live_agents"] is None and now["capacity"] is None
            assert now["keys_missing"] == 0, "the provider keys page counts the missing keys: this deployment's key resolves"

    run(root, scenario())


@pytest.mark.postgres
def test_a_team_builder_and_a_team_member_are_refused_and_receive_no_numbers(api_db, tmp_path_factory, monkeypatch) -> None:
    from test_team_builder_gate import MIA, PAT, ZED, seed
    from agentogami.hosts.identity_registry import TEAM_INVITES_VAR

    tmp = tmp_path_factory.mktemp("overview")
    root = people_client(tmp)
    monkeypatch.setenv(TEAM_INVITES_VAR, "1")

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            await seed(api)
        async with served(api_db, tmp, root, clean=False) as api:
            for email, status, code in ((MIA, 403, "owner_only"), (ZED, 403, "member")):
                browser = await api.browser(email)
                for query in ("", "?days=30"):
                    answer = await browser.get(OVERVIEW + query, headers=SAFE)
                    assert answer.status_code == status and answer.json()["code"] == code, (email, answer.text)
                    assert "spend" not in answer.text and "accounts" not in answer.text
            owner = await api.browser(PAT)               # the account's owner is not the deployment's operator either
            assert (await owner.get(OVERVIEW, headers=SAFE)).status_code == 404

    run(root, scenario())


@pytest.mark.postgres
def test_the_answer_on_the_real_host_carries_account_ids_and_counts_never_content(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("overview")
    root = people_client(tmp)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            engine = api.host.engine
            api.kernel.clock.now = NOW           # the host's clock is the tests' own: the planted set is dated around it
            plant = planted()
            # the host's own client id is `t1`: plant the same set under it, on the host's real database
            moved = Plant()
            for table, values in plant.rows:
                values = dict(values)
                if values.get("client_id") == CLIENT:
                    values["client_id"] = "t1"
                moved.add(table, **values)
            await wipe(engine)
            await insert_rows(engine, moved)
            try:
                answer = await api.client.get(OVERVIEW + "?days=30", headers=OPS)
                assert answer.status_code == 200, answer.text
                body = answer.json()
                assert body["spend"]["total"] > 0 and body["accounts"]["top"][0]["account"] == TENANT_A
                everything = answer.text
                for private in (PRIVATE_TEXT, PRIVATE_EMAIL, "example.net", "@", "4111", "att_", "run_"):
                    assert private not in everything, private
                for secret in (*TOKENS.values(), GOOGLE_SECRET, *PLANTED.values(), "api_key", "sk-", "bearer", "password"):
                    assert secret.lower() not in everything.lower(), secret
            finally:
                await wipe(engine)

    run(root, scenario())


@pytest.mark.postgres
def test_a_second_request_within_a_minute_is_answered_from_the_cache_without_reading(api_db, tmp_path_factory, monkeypatch) -> None:
    tmp = tmp_path_factory.mktemp("overview")
    root = people_client(tmp)
    reads: list[int] = []
    real = admin_overview.read_overview

    async def counted(*args, **kwargs):
        reads.append(kwargs["days"])
        return await real(*args, **kwargs)

    monkeypatch.setattr(admin_overview, "read_overview", counted)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            first = (await api.client.get(OVERVIEW, headers=OPS)).json()
            second = (await api.client.get(OVERVIEW, headers=OPS)).json()
            assert first == second and reads == [7]
            await api.client.get(OVERVIEW + "?days=30", headers=OPS)
            assert reads == [7, 30]

    run(root, scenario())


def test_the_route_is_on_the_operator_only_list() -> None:
    from agentogami.hosts import team_roles

    assert ("GET", OVERVIEW) in team_roles.OWNER_ONLY_ROUTES


# --- why a run failed ----------------------------------------------------------------------------------------------------------

def a_failure(p: Plant, run_id: str, at: datetime, *, tenant: str, error: str, reason: str | None = None) -> None:
    """The `run.failed` event runtime writes when the run ends failed: the error's class name and, when it named one, a fixed code."""
    _seq[run_id] = _seq.get(run_id, 0) + 1
    p.add(tables.outbox_events, client_id=CLIENT, tenant_id=tenant, event_id="ev_" + uuid4().hex, schema_version=1, seq=_seq[run_id],
          ts=at, type="run.failed", session_id="s-" + run_id, run_id=run_id, segment_id="seg", root_run_id=run_id, parent_run_id=None,
          op_id=None, attempt_id=None, payload={"generation": 1, "segment_id": "seg", "error": error,
                                                **({} if reason is None else {"reason": reason})},
          exported_at=None, created_at=at)


@pytest.mark.postgres
def test_a_failed_runs_recorded_reason_is_counted_not_unknown(api_db) -> None:
    """Regression: every failed run was counted as `unknown`, because the reason was read from the run row's limit columns, which only a
    limit fills. The reason is on the run's `run.failed` event: its fixed code when there is one, else the error's class name."""
    p = Plant()
    for hours, reason in ((1, "provider_auth"), (2, "provider_auth"), (30, "provider_unavailable")):
        run_id = a_run(p, "failed", ago(hours=hours), tenant=TENANT_A)
        a_failure(p, run_id, ago(hours=hours), tenant=TENANT_A, error="ProviderAuthFailed", reason=reason)
    named = a_run(p, "failed", ago(hours=3), tenant=TENANT_B)
    a_failure(p, named, ago(hours=3), tenant=TENANT_B, error="VolatileStateFailed")                # no fixed code: the class name
    a_run(p, "failed", ago(hours=4), tenant=TENANT_B)                                             # its events were erased: unknown
    odd = a_run(p, "failed", ago(hours=5), tenant=TENANT_B)
    a_failure(p, odd, ago(hours=5), tenant=TENANT_B, error="not a <name>; " + PRIVATE_TEXT)       # never shown as it is
    done = a_run(p, "completed", ago(hours=1), tenant=TENANT_A)
    a_failure(p, done, ago(hours=1), tenant=TENANT_A, error="Ignored")                            # a completed run is no failure
    a_run(p, "limit_reached", ago(hours=1), tenant=TENANT_A, limit_reason="budget")

    async def go():
        engine = api_db.engine()
        try:
            await wipe(engine)
            await insert_rows(engine, p)
        finally:
            await engine.dispose()

    run_async(go())
    try:
        runs = read(api_db)["runs"]
        assert (runs["failed"], runs["failed_24h"]) == (6, 5)
        assert runs["failed_by_reason"] == {"provider_auth": 2, "unknown": 2, "provider_unavailable": 1, "volatile_state_failed": 1}
        assert runs["limited_by_reason"] == {"budget": 1}
        assert PRIVATE_TEXT not in json.dumps(runs)
    finally:
        run_async(_clean(api_db))


# --- how full the deployer is --------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("live, slots, state, percent", [
    (39, 50, "normal", 78), (40, 50, "warning", 80), (45, 50, "warning", 90), (49, 50, "warning", 98),
    (50, 50, "reached", 100), (52, 50, "reached", 104), (0, 50, "normal", 0)])
def test_live_capacity_warns_from_the_same_eighty_percent_as_the_money(live, slots, state, percent) -> None:
    view = {"deployer": "up", "live_agents": live, "capacity": {"ports": slots, "blocks": 2048, "slots": slots}}
    assert admin_overview.live_capacity(view) == {"live": live, "slots": slots, "percent": percent, "state": state}


def test_live_capacity_is_off_when_the_room_or_the_count_is_unknown() -> None:
    assert admin_overview.live_capacity(spool_view(None))["state"] == "off"
    assert admin_overview.live_capacity({"live_agents": 4, "capacity": None}) == {"live": 4, "slots": None, "percent": None, "state": "off"}
    assert admin_overview.live_capacity({"live_agents": 0, "capacity": {"ports": 0, "blocks": 0, "slots": 0}})["state"] == "off"


@pytest.mark.postgres
def test_the_marks_read_carries_the_live_capacity_for_the_operator_and_refuses_everyone_else(api_db, tmp_path_factory, monkeypatch) -> None:
    """Studio's operator marks poll `GET /api/admin/spend-today`; it carries the deployer's room beside the money, so a deployment at
    45 of 50 live agents is marked like one at 90% of its spending limit. Everyone but the operator still gets the admin area's 404."""
    tmp = tmp_path_factory.mktemp("capacity")
    spool = tmp_path_factory.mktemp("spool")
    beat(spool, capacity={"ports": 50, "blocks": 2048})
    for number in range(1, 46):
        serve_state(spool, number, "live")
    monkeypatch.setenv("AGENTOGAMI_GOLIVE_DIR", str(spool))
    root = people_client(tmp)
    marks = "/api/admin/spend-today"

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            boss = await api.browser(BOSS["email"])
            for client, headers in ((api.client, OPS), (boss, SAFE)):
                answer = await client.get(marks, headers=headers)
                assert answer.status_code == 200 and answer.headers["cache-control"] == "no-store", answer.text
                assert answer.json()["live_capacity"] == {"live": 45, "slots": 50, "percent": 90, "state": "warning"}
            assert (await api.client.get(OVERVIEW, headers=OPS)).json()["now"]["live_capacity"]["state"] == "warning"
            rita = await api.browser(RITA["email"])
            absent = await api.client.get("/api/admin/not-a-route", headers=ALICE)
            for name, client, headers in (("alice (a client token)", api.client, ALICE), ("carol (operator of another account)", api.client, CAROL),
                                          ("rita (Google, not admin)", rita, SAFE)):
                refused = await client.get(marks, headers=headers)
                assert refused.status_code == 404 and refused.content == absent.content, (name, refused.text)
            assert (await api.client.get(marks)).status_code == 401

    run(root, scenario())


@pytest.mark.postgres
def test_a_failure_is_counted_once_under_one_reason_whether_it_was_recorded_as_a_code_or_a_class_name(api_db) -> None:
    """Regression: the Overview listed "ByokKeyUnavailable 2" beside "account's own key not usable 1", the same reason under two names,
    and showed internal class names (Fatal, SecretUnavailable). Every recorded failure maps through one closed list to one reason code;
    a class name outside the list is passed on as it is, for Studio's "another reason" with the name beside it."""
    p = Plant()
    for hours, error, reason in ((1, "ByokKeyUnavailable", "byok_key_unavailable"), (2, "ByokKeyUnavailable", None),
                                 (3, "SpecRejected", "byok_key_unavailable"), (4, "Fatal", None), (5, "Fatal", "provider_auth"),
                                 (6, "Transient", None), (7, "SecretUnavailable", None), (8, "UnexpectedModelBehavior", None),
                                 (9, "pending_calls", None), (10, "SomethingNew", None)):
        run_id = a_run(p, "failed", ago(hours=hours), tenant=TENANT_A)
        a_failure(p, run_id, ago(hours=hours), tenant=TENANT_A, error=error, reason=reason)

    async def go():
        engine = api_db.engine()
        try:
            await wipe(engine)
            await insert_rows(engine, p)
        finally:
            await engine.dispose()

    run_async(go())
    try:
        runs = read(api_db)["runs"]
        assert runs["failed"] == 10
        assert runs["failed_by_reason"] == {"byok_key_unavailable": 3, "model_answer_unusable": 1, "pending_calls": 1,
                                            "provider_auth": 1, "provider_error": 1, "provider_unavailable": 1,
                                            "secret_unavailable": 1, "SomethingNew": 1}
    finally:
        run_async(_clean(api_db))


def test_every_failure_reason_the_overview_names_has_words_in_english_and_persian_and_studio_knows_the_same_list() -> None:
    """The closed list is one list: each code the server may send has Studio's words in both languages, and Studio's list of known
    codes is exactly the server's (anything else is "another reason" with its code beside it)."""
    from agentogami.hosts.admin_overview import FAILURE_REASONS, failure_reason

    ui = Path(__file__).resolve().parents[2] / "ui" / "src"
    for language in ("en", "fa"):
        words = json.loads((ui / "i18n" / "messages" / f"admin.{language}.json").read_text(encoding="utf-8"))
        assert {code for code in FAILURE_REASONS if not words.get(f"admin.ov.failure.{code}")} == set(), language
        assert words.get("admin.ov.failure.other")
    screen = (ui / "screens" / "AdminOverview.tsx").read_text(encoding="utf-8")
    listed = re.search(r"const FAILURES = \[([^\]]*)\]", screen)
    assert listed is not None
    assert set(re.findall(r"'([a-z_]+)'", listed.group(1))) == set(FAILURE_REASONS)
    assert all(failure_reason(code) == code for code in FAILURE_REASONS)
    assert failure_reason("ByokKeyUnavailable") == "byok_key_unavailable"
    assert failure_reason(None) == failure_reason("not a <name>") == "unknown"
