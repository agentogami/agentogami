"""The admin panel's money caps, `GET` and `PUT /api/admin/budget-caps`, on the real host and Postgres.

The contract the Studio screen codes against (`hosts/admin_routes.py`): the caps in force in integer micro-units, where they come
from, the revision a save carries and today's deployment row; a save answers the same shape; a stale save is 409, a refused value
422 with one sentence naming the field, and a non-operator the admin area's 404, with nothing written in any of them. The brake's
own behaviour under a save is `tests/kernel/budget/test_caps.py`.
"""

from __future__ import annotations

from typing import Any

import dataclasses

import pytest
from sqlalchemy import text
from test_api import ALICE, BOB, CAROL, OPS, Clock, api_client, api_db, no_network, on_the_host, serving  # noqa: F401
from wiring_harness import edit_yaml, settings_for

pytestmark = [pytest.mark.postgres, pytest.mark.usefixtures("studio_on_a_non_brain_client")]

PLATFORM, TRIAL, PAID = 5_000_000_000, 2_000_000, 50_000_000   # the brain's USD 5,000 and the owner's USD 2 and 50
PATH = "/api/admin/budget-caps"
RUN_FILE, HOME_TURN = 5_000_000, 8_000_000   # The file's per-run limit (USD 5) and the Home turn's own spend, the floor


def run_limits(api: Any, **change: Any) -> dict[str, Any]:
    """What the view says about the two run limits on this host, which is not the brain host: both are "not used here" (the
    files' side is null; only the brain host applies a saved limit, `wiring.owns_run_limits`), with `change` on top."""
    return {"per_run": None, "per_run_file": None, "per_run_saved": False, "per_run_min": HOME_TURN,
            "task_runs_max": None, "task_runs_max_file": None, "task_runs_max_saved": False,
            "task_runs_max_upper": api.host.settings.claim_limit - 1, **change}


def capped_client(tmp_path: Any) -> Any:
    """The API tests' client with a platform day cap in the spec, a trial cap in the deploy file and a paid plan."""
    root = api_client(tmp_path)
    edit_yaml(root / "agent.yaml", lambda raw: raw["budget"].update(per_deployment_day=5000, per_run=5))   # The file's USD 5 run
    edit_yaml(root / "deploy" / "dev.yaml", lambda raw: raw.update(budget={"principal_day": {"currency": "USD", "amount": TRIAL}}))
    (root / "deploy" / "dev.plans.yaml").write_text(
        f"paid:\n  day: {{currency: USD, amount: {PAID}}}\n  accounts: [acme]\n", encoding="utf-8")
    return root


def own_settings(api_db: Any, tmp: Any, root: Any) -> Any:
    """The host's settings with the client id `t1`: OPS (account t1, operator) is then the deployment's own operator, the one the
    caps routes accept (review round 1); CAROL (account t2, operator) is an operator of another account, whom they refuse."""
    return dataclasses.replace(settings_for(api_db, tmp, root), client_id="t1")


async def stored(api: Any) -> list[Any]:
    """Every row a save may touch: nothing written means this is unchanged."""
    async with api.host.engine.connect() as conn:
        return [list(await conn.execute(text("SELECT * FROM budget_caps ORDER BY client_id"))),
                list(await conn.execute(text("SELECT * FROM budget_scopes WHERE kind IN ('deployment', 'principal') "
                                             "ORDER BY client_id, kind, key, period")))]


def test_the_operator_reads_and_saves_the_caps_and_a_bad_save_writes_nothing(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("caps")
    root = capped_client(tmp)
    clock = Clock()

    async def scenario() -> None:
        async with serving(own_settings(api_db, tmp, root), root, clock=clock) as api:
            client = api.client
            async with api.host.engine.begin() as conn:
                await conn.execute(text("DELETE FROM budget_caps"))   # the module's schema is shared: start unsaved
            shown = await client.get(PATH, headers=OPS)
            assert shown.status_code == 200, shown.text
            assert shown.json() == {
                **run_limits(api),
                "currency": "USD", "platform_day": PLATFORM, "trial_day": TRIAL, "paid_day": PAID, "paid_accounts": ["acme"],
                "revision": 0, "source": "files", "updated_by": None, "updated_at": None,
                "today": {"period": "2001-02-03", "platform_spent": 0, "platform_held": 0}}

            before = await stored(api)
            base = {name: shown.json()[name] for name in ("platform_day", "trial_day", "paid_day", "paid_accounts", "revision")}
            base.update(per_run=None, task_runs_max=None)
            for change, field in (({"platform_day": 0}, "platform_day"), ({"trial_day": "2"}, "trial_day"),
                                  ({"paid_accounts": ["*"]}, "paid_accounts"), ({"paid_accounts": ["a", "a"]}, "paid_accounts"),
                                  ({"platform_day": None}, "platform_day"), ({"revision": -1}, "revision"),
                                  ({"currency": "EUR"}, "currency")):
                refused = await client.put(PATH, headers=OPS, json={**base, **change})
                assert refused.status_code == 422, (change, refused.text)
                assert isinstance(refused.json()["detail"], str) and field in refused.json()["detail"], refused.text
            malformed = await client.put(PATH, headers={**OPS, "Content-Type": "application/json"}, content=b"{not json")
            assert malformed.status_code == 422 and isinstance(malformed.json()["detail"], str)
            assert await stored(api) == before

            change = {"platform_day": 6_000_000_000, "trial_day": 3_000_000, "paid_day": PAID, "paid_accounts": ["acme", "bolt"],
                      "per_run": None, "task_runs_max": None, "revision": 0}
            saved = await client.put(PATH, headers=OPS, json=change)
            assert saved.status_code == 200, saved.text
            assert saved.json() == {
                **run_limits(api),
                "currency": "USD", "platform_day": 6_000_000_000, "trial_day": 3_000_000, "paid_day": PAID,
                "paid_accounts": ["acme", "bolt"], "revision": 1, "source": "admin", "updated_by": "u9",
                "updated_at": clock.now.isoformat(), "today": {"period": "2001-02-03", "platform_spent": 0, "platform_held": 0}}
            assert (await client.get(PATH, headers=OPS)).json() == saved.json()
            async with api.host.engine.connect() as conn:
                [row] = (await conn.execute(text("SELECT tenant_id, allowance FROM budget_scopes WHERE kind = 'deployment' "
                                                 "AND period = '2001-02-03'"))).all()
            assert tuple(row) == ("*", 6_000_000_000), "today's platform row has the new cap at once"

            after = await stored(api)
            stale = await client.put(PATH, headers=OPS, json={**change, "trial_day": 9})   # still revision 0
            assert stale.status_code == 409 and isinstance(stale.json()["detail"], str), stale.text
            assert await stored(api) == after

    on_the_host(root, scenario())


def test_a_non_operator_gets_the_admin_areas_404_and_nothing_is_written(api_db, tmp_path_factory) -> None:
    tmp = tmp_path_factory.mktemp("caps")
    root = capped_client(tmp)

    async def scenario() -> None:
        async with serving(own_settings(api_db, tmp, root), root) as api:
            client = api.client
            before = await stored(api)
            # ALICE and BOB hold no operator scope; CAROL is an operator, but of the account t2, not the deployment's own
            # (review round 1: she could put her own account on paid at 2**63-1). Each gets the admin area's 404.
            for who in (ALICE, BOB, CAROL):
                absent = await client.get("/api/admin/not-a-route", headers=who)
                for answer in (await client.get(PATH, headers=who),
                               await client.put(PATH, headers=who, json={"platform_day": 1, "trial_day": 1,
                                                                         "paid_day": 2**63 - 1, "paid_accounts": ["t2"],
                                                                         "per_run": 1, "task_runs_max": 1, "revision": 0})):
                    assert answer.status_code == absent.status_code == 404, answer.text
                    assert answer.content == absent.content
            assert await stored(api) == before
            assert (await client.get(PATH)).status_code == 401

    on_the_host(root, scenario())
