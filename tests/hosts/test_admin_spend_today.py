"""The platform's daily limit on the Overview (`hosts/admin_overview.py`): how much of today's limit is spent, the unpaid accounts' day and
the accounts the brake has stopped, and who may read them.

The figure is the brake's own: today's `deployment` row of `budget_scopes`, settled plus held against its allowance, so a run that holds
money counts as the brake counts it. The states are `normal`, `warning` from 80% (the same mark as an account near its cap) and `reached`
when the brake refuses (settled + held at or over the allowance); no platform limit is `off`. Nothing here is written, and the answer holds
account ids and amounts only.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from sqlalchemy import insert
from test_admin_overview import CLIENT, NOW, OVERVIEW, TENANT_A, TENANT_B, TENANT_C, TENANT_D, Plant, _clean, insert_rows, read, wipe
from test_admin_people import BOSS, RITA, SAFE, people_client, run, served
from test_api import ALICE, CAROL, OPS, api_db, no_network  # noqa: F401 (fixtures)

from agentogami.contracts import Cost, Scope
from agentogami.hosts.admin_overview import paid_accounts, platform_today
from agentogami.kernel.budget.scopes import PeriodAllowances
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from agentogami.testing.db import PgSchema, run_async

pytestmark = [pytest.mark.usefixtures("studio_on_a_non_brain_client")]

TODAY = NOW.strftime("%Y-%m-%d")
SPEND_TODAY = "/api/admin/spend-today"
FILES = PeriodAllowances(deployment_day=Cost(amount=10_000, currency="USD"), principal_day=Cost(amount=1_000, currency="USD"))


def deployment_row(settled: int, held: int = 0, allowance: int = 10_000, *, client: str = CLIENT, period: str = TODAY) -> Plant:
    p = Plant()
    p.add(tables.budget_scopes, client_id=client, tenant_id="*", kind="deployment", key=client, period=period, currency="USD",
          allowance=allowance, settled=settled, held=held, model_requests=1, tool_calls=0)
    return p


def account_row(p: Plant, tenant: str, subject: str, settled: int, held: int = 0, allowance: int = 1_000, period: str = TODAY,
                client: str = CLIENT) -> None:
    p.add(tables.budget_scopes, client_id=client, tenant_id=tenant, kind="principal", key=json.dumps([tenant, subject]), period=period,
          currency="USD", allowance=allowance, settled=settled, held=held, model_requests=1, tool_calls=0)


def plant(schema: PgSchema, p: Plant) -> None:
    async def go():
        engine = schema.engine()
        try:
            await wipe(engine)
            await insert_rows(engine, p)
        finally:
            await engine.dispose()

    run_async(go())


def platform(schema: PgSchema, files: PeriodAllowances = FILES, now: datetime = NOW) -> dict:
    async def go():
        engine = schema.engine()
        try:
            async with SqlUnitOfWorkFactory(engine)(Scope.system(CLIENT)) as uow:
                return await platform_today(uow, files, client_id=CLIENT, now=now)
        finally:
            await engine.dispose()

    return run_async(go())


@pytest.fixture
def clean(api_db: PgSchema):
    run_async(_clean(api_db))
    yield api_db
    run_async(_clean(api_db))


# --- the platform's own figure ----------------------------------------------------------------------------------------------------

@pytest.mark.postgres
@pytest.mark.parametrize("settled, held, state, percent", [
    (7_999, 0, "normal", 79),          # one micro under 80%
    (8_000, 0, "warning", 80),         # exactly the mark counts
    (6_000, 2_000, "warning", 80),     # a hold counts as the brake counts it
    (9_999, 0, "warning", 99),
    (10_000, 0, "reached", 100),
    (4_000, 6_000, "reached", 100),    # settled plus held at the allowance is the brake's refusal
    (9_000, 2_500, "reached", 115),    # over it stays reached; the percent is not clamped on the server
    (0, 0, "normal", 0),
])
def test_the_state_follows_settled_plus_held_against_the_rows_own_allowance(clean, settled, held, state, percent) -> None:
    plant(clean, deployment_row(settled, held))
    found = platform(clean)
    assert (found["state"], found["percent"], found["spent"], found["limit"], found["currency"]) == (state, percent, settled + held, 10_000, "USD")


@pytest.mark.postgres
def test_the_limit_is_the_one_the_row_carries_not_the_files(clean) -> None:
    plant(clean, deployment_row(5_000, allowance=6_000))          # an operator saved a lower limit: the row follows it
    found = platform(clean)
    assert (found["limit"], found["state"], found["percent"]) == (6_000, "warning", 83)


@pytest.mark.postgres
def test_a_day_with_no_row_yet_is_zero_spent_against_the_limit_in_force(clean) -> None:
    found = platform(clean)
    assert found == {"currency": "USD", "spent": 0, "limit": 10_000, "percent": 0, "state": "normal"}


@pytest.mark.postgres
def test_no_platform_limit_is_off_and_never_a_warning(clean) -> None:
    found = platform(clean, PeriodAllowances(principal_day=Cost(amount=1_000, currency="USD")))
    assert found["state"] == "off" and found["limit"] is None and found["percent"] is None


@pytest.mark.postgres
def test_only_todays_row_of_this_deployment_counts(clean) -> None:
    p = deployment_row(10_000, period="2026-12-09")                         # yesterday was full
    for table, values in deployment_row(10_000, client="c2").rows:         # another deployment is full today
        p.add(table, **values)
    plant(clean, p)
    assert platform(clean)["state"] == "normal"


# --- the accounts --------------------------------------------------------------------------------------------------------------------

def accounts(schema: PgSchema, paid: frozenset[str] = frozenset()) -> dict:
    async def go():
        engine = schema.engine()
        try:
            from agentogami.hosts.admin_overview import read_overview
            async with SqlUnitOfWorkFactory(engine)(Scope.system(CLIENT)) as uow:
                return (await read_overview(uow.session, uow.scope, now=NOW, days=7, currency="USD", paid_accounts=paid))["accounts"]
        finally:
            await engine.dispose()

    return run_async(go())


@pytest.mark.postgres
def test_unpaid_accounts_stopped_accounts_and_near_cap_are_counted_by_the_brakes_own_rule(clean) -> None:
    p = Plant()
    account_row(p, TENANT_A, "u1", settled=1_000)                  # reached: stopped
    account_row(p, TENANT_B, "u2", settled=400, held=600)         # reached through a hold: stopped
    account_row(p, TENANT_C, "u3", settled=700, held=100)         # 80% with a hold: near, not stopped
    account_row(p, TENANT_D, "u4", settled=799)                    # one micro under 80%
    account_row(p, "u-eeee", "u5", settled=0)                      # a row with nothing spent is not active
    account_row(p, TENANT_A, "u1", settled=1_000, period="2026-12-09")        # yesterday never counts
    account_row(p, TENANT_A, "x1", settled=1_000, client="c2")     # another deployment never counts
    plant(clean, p)
    found = accounts(clean)
    assert found["stopped"] == 2
    assert found["near_cap"] == 3                                  # A, B and C (the stopped ones are past 80% too)
    assert found["unpaid"] == {"active": 4, "spent": 1_000 + 1_000 + 800 + 799}


@pytest.mark.postgres
def test_paid_accounts_are_not_unpaid_but_a_stopped_paid_account_is_still_stopped(clean) -> None:
    p = Plant()
    account_row(p, TENANT_A, "u1", settled=500)
    account_row(p, TENANT_B, "u2", settled=3_000, allowance=3_000)    # a paid account at its own, higher limit
    plant(clean, p)
    found = accounts(clean, frozenset({TENANT_B}))
    assert found["unpaid"] == {"active": 1, "spent": 500} and found["stopped"] == 1


@pytest.mark.postgres
def test_an_empty_day_reads_as_zeros(clean) -> None:
    found = accounts(clean)
    assert found["unpaid"] == {"active": 0, "spent": 0} and found["stopped"] == 0 and found["near_cap"] == 0


@pytest.mark.postgres
def test_the_paid_accounts_are_the_hand_marked_and_the_subscribed_ones_of_the_saved_row(clean) -> None:
    async def go():
        engine = clean.engine()
        try:
            async with SqlUnitOfWorkFactory(engine)(Scope.system(CLIENT)) as uow:
                before = await paid_accounts(uow, PeriodAllowances(), client_id=CLIENT)
                await uow.session.execute(insert(tables.budget_caps).values(
                    client_id=CLIENT, tenant_id="*", currency="USD", platform_day=10_000, trial_day=1_000, paid_day=3_000, paid_accounts=[TENANT_A],
                    subscribed_accounts=[TENANT_B], revision=1, updated_by="boss", updated_at=NOW))
                after = await paid_accounts(uow, FILES, client_id=CLIENT)
                return before, after
        finally:
            await engine.dispose()

    before, after = run_async(go())
    assert before == frozenset() and after == frozenset({TENANT_A, TENANT_B})
    run_async(_wipe_caps(clean))


async def _wipe_caps(schema: PgSchema) -> None:
    engine = schema.engine()
    try:
        async with engine.begin() as conn:
            await conn.execute(tables.budget_caps.delete())
    finally:
        await engine.dispose()


# --- on the real host: the cache, the access, the content ---------------------------------------------------------------------------

def host_plant(p: Plant) -> Plant:
    moved = Plant()
    for table, values in p.rows:
        moved.add(table, **{**values, "client_id": "t1" if values.get("client_id") == CLIENT else values["client_id"], **(
            {"key": "t1"} if values.get("kind") == "deployment" else {})})
    return moved


@pytest.mark.postgres
def test_the_platform_figure_is_read_fresh_on_every_request_while_the_rest_stays_cached(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("overview")
    root = people_client(tmp)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            api.kernel.clock.now = NOW
            engine = api.host.engine
            await wipe(engine)
            await insert_rows(engine, host_plant(deployment_row(1_000, allowance=10_000)))
            try:
                first = (await api.client.get(OVERVIEW, headers=OPS)).json()
                assert first["now"]["spend_today"]["state"] == "normal"
                async with engine.begin() as conn:       # the brake spends the day while the page is cached
                    await conn.execute(tables.budget_scopes.update().where(tables.budget_scopes.c.kind == "deployment").values(settled=10_000))
                second = (await api.client.get(OVERVIEW, headers=OPS)).json()
                assert second["now"]["spend_today"]["state"] == "reached" and second["now"]["spend_today"]["spent"] == 10_000
                assert second["runs"] == first["runs"] and second["spend"] == first["spend"]       # the rest is the cached read
                light = (await api.client.get(SPEND_TODAY, headers=OPS)).json()
                assert {key: value for key, value in light.items() if key != "live_capacity"} == second["now"]["spend_today"]
                assert light["live_capacity"] == second["now"]["live_capacity"]
            finally:
                await wipe(engine)

    run(root, scenario())


@pytest.mark.postgres
def test_nobody_but_the_deployments_operator_receives_the_platforms_day(api_db, tmp_path_factory, monkeypatch) -> None:
    from test_team_builder_gate import MIA, PAT, ZED, seed
    from agentogami.hosts.identity_registry import TEAM_INVITES_VAR

    tmp = tmp_path_factory.mktemp("overview")
    root = people_client(tmp)
    monkeypatch.setenv(TEAM_INVITES_VAR, "1")

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            await seed(api)
        async with served(api_db, tmp, root, clean=False) as api:
            api.kernel.clock.now = NOW
            await insert_rows(api.host.engine, host_plant(deployment_row(9_000)))
            try:
                rita = await api.browser(RITA["email"])
                absent = await api.client.get("/api/admin/not-a-route", headers=ALICE)
                for route in (SPEND_TODAY, OVERVIEW):
                    nobody = await api.client.get(route)
                    assert nobody.status_code == 401 and "9000" not in nobody.text and "spend_today" not in nobody.text
                    for who in ({"client": api.client, "headers": ALICE}, {"client": api.client, "headers": CAROL},
                                {"client": rita, "headers": SAFE}):
                        answer = await who["client"].get(route, headers=who["headers"])
                        assert answer.status_code == 404 and answer.content == absent.content, (route, answer.text)
                    for email, status, code in ((MIA, 403, "owner_only"), (ZED, 403, "member")):
                        answer = await (await api.browser(email)).get(route, headers=SAFE)
                        assert answer.status_code == status and answer.json()["code"] == code
                        assert "spent" not in answer.text and "limit" not in answer.text and "9000" not in answer.text
                    assert (await (await api.browser(PAT)).get(route, headers=SAFE)).status_code == 404
            finally:
                await wipe(api.host.engine)

    run(root, scenario())


@pytest.mark.postgres
def test_the_operators_answer_holds_amounts_and_account_ids_never_content(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("overview")
    root = people_client(tmp)

    async def scenario() -> None:
        async with served(api_db, tmp, root) as api:
            api.kernel.clock.now = NOW
            p = deployment_row(8_400)
            account_row(p, TENANT_A, "someone.private@example.net", settled=1_000)       # a subject id that looks like an address
            await wipe(api.host.engine)
            await insert_rows(api.host.engine, host_plant(p))
            try:
                light = await api.client.get(SPEND_TODAY, headers=OPS)
                assert light.status_code == 200 and light.headers["cache-control"] == "no-store"
                assert set(light.json()) == {"currency", "spent", "limit", "percent", "state", "live_capacity"}
                body = (await api.client.get(OVERVIEW, headers=OPS)).json()
                assert body["accounts"]["stopped"] == 1 and body["accounts"]["unpaid"]["active"] == 1
                assert body["now"]["spend_today"]["state"] in {"warning", "normal", "reached", "off"}
                for text in (light.text, json.dumps(body)):
                    assert "example.net" not in text and "someone.private" not in text and "@" not in text
            finally:
                await wipe(api.host.engine)

    run(root, scenario())


def test_the_light_route_is_on_the_operator_only_list() -> None:
    from agentogami.hosts import team_roles

    assert ("GET", SPEND_TODAY) in team_roles.OWNER_ONLY_ROUTES
