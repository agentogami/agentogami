"""A live agent that stops at its day spending limit says so to the visitor and tells its owner once that day.

The engine is the only source: a run ended `limit_reached(budget)` while the deployment's day row (`budget_scopes`, written by
the budget brake alone) was spent and the run's own row was not. Nothing the model says, and no per-run stop, raises either.

- `test_a_run_stopped_at_the_day_limit_tells_the_visitor_and_the_owner_once`: a model answer that claims the limit is reached
  raises nothing; then the day row is spent, two visitors are stopped by the brake, each reads the neutral day-limit word (no
  amount, no "budget", "key" or "owner" in the public body), and the staff desk carries one notice: the amount, when the
  first stop happened, and until when.
- `test_a_per_run_stop_is_not_the_day_limit`: a run stopped by its own per-run limit keeps the generic failure and raises no
  notice.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from delivery_harness import delivery_client, serving_delivery, working
from test_api import BOB, api_db, fetch, no_network, on_the_host  # noqa: F401
from test_delivery_widget import auth, open_session
from wiring_harness import edit_yaml, settings_for

from agentogami.kernel.state import tables
from agentogami.testing.census.models import Text, ToolCall
from agentogami.testing.db import PgSchema

postgres = pytest.mark.postgres
DAY_LIMIT_MICRO = 1_000_000          # USD 1.00 a day


def _root(tmp_path: Path, *, per_run: float = 0.50) -> Path:
    root = delivery_client(tmp_path)

    def spec(raw):
        raw["budget"] = {**raw["budget"], "per_run": per_run, "per_deployment_day": DAY_LIMIT_MICRO / 1_000_000}
    edit_yaml(root / "agent.yaml", spec)

    def deploy(raw):
        raw["identity"]["tokens"][1].update(client_staff=True)     # bob, staff of t1 (the widget's account)
    edit_yaml(root / "deploy" / "dev.yaml", deploy)
    return root


async def _until_ended(api, session, run_id, tries=500) -> dict:
    for _ in range(tries):
        view = (await api.client.get(f"/widget/v1/runs/{run_id}", headers=auth(session))).json()
        if view["state"] in ("done", "failed"):
            return view
        await asyncio.sleep(0.02)
    raise AssertionError(f"run {run_id} never ended: {view}")


async def _ask(api, session, words: str, key: str) -> tuple[str, dict]:
    sent = await api.client.post("/widget/v1/messages", headers=auth(session), json={"input": words, "request_key": key})
    assert sent.status_code == 202, sent.text
    run_id = sent.json()["run_id"]
    async with working(api.kernel):
        return run_id, await _until_ended(api, session, run_id)


async def _spend_the_day(api) -> None:
    """Today's deployment row, spent to its allowance: the state the brake leaves after the day's answers. The row is the brake's
    own (the earlier answer made it); the test moves its counter only."""
    client = api.kernel.host.settings.client_id
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    scopes = tables.budget_scopes
    async with api.host.engine.begin() as connection:
        changed = await connection.execute(scopes.update().where(
            scopes.c.client_id == client, scopes.c.kind == "deployment", scopes.c.key == client, scopes.c.period == today)
            .values(settled=scopes.c.allowance, held=0))
    assert changed.rowcount == 1, "the earlier answer made today's row"


async def _stopped_at(api, run_id) -> datetime:
    [row] = await fetch(api.host, "SELECT created_at FROM outbox_events WHERE client_id = :c AND run_id = :r "
                        "AND type = 'run.limit_reached'", c=api.kernel.host.settings.client_id, r=run_id)
    return row["created_at"]


@postgres
def test_a_run_stopped_at_the_day_limit_tells_the_visitor_and_the_owner_once(api_db: PgSchema, tmp_path: Path) -> None:
    root = _root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> dict:
        claim = Text("I have reached my daily spending limit, please come back tomorrow.")
        async with serving_delivery(settings, root, replies=[claim]) as api:
            seen: dict = {}
            first = await open_session(api)
            _, seen["claimed"] = await _ask(api, first, "Are you open?", "k-claim")
            seen["desk_before"] = (await api.client.get("/api/staff-desk", headers=BOB)).json()
            await _spend_the_day(api)
            one, seen["one"] = await _ask(api, first, "What are your hours?", "k-1")
            second = await open_session(api)
            two, seen["two"] = await _ask(api, second, "Do you deliver?", "k-2")
            seen["runs"] = await fetch(api.host, "SELECT run_id, status, limit_reason FROM runs WHERE client_id = :c "
                                       "AND run_id IN (:a, :b)", c=api.kernel.host.settings.client_id, a=one, b=two)
            seen["first_stop"] = await _stopped_at(api, one)
            seen["desk"] = await api.client.get("/api/staff-desk", headers=BOB)
            return seen

    seen = on_the_host(root, scenario())
    assert seen["claimed"]["state"] == "done" and "failure" not in seen["claimed"], "a model's words raise no day limit"
    assert seen["desk_before"].get("day_limit") is None, "nor a notice"
    assert {(row["status"], row["limit_reason"]) for row in seen["runs"]} == {("limit_reached", "budget")}
    for view in (seen["one"], seen["two"]):
        assert view["state"] == "failed" and view["failure"] == "day_limit", view
        public = repr(view).lower()
        assert not any(word in public for word in ("budget", "key", "owner", "usd", "1.00", "spend")), view
    assert seen["desk"].status_code == 200, seen["desk"].text
    notice = seen["desk"].json()["day_limit"]
    stopped = seen["first_stop"].astimezone(timezone.utc)
    midnight = (stopped + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    assert notice == {"amount": "1.00", "currency": "USD", "display": "USD 1.00",
                      "stopped_at": stopped.isoformat(), "until": midnight.isoformat()}, \
        "one notice for the day: the first stop's time, never the second visitor's"


@postgres
def test_a_per_run_stop_is_not_the_day_limit(api_db: PgSchema, tmp_path: Path) -> None:
    root = _root(tmp_path, per_run=0.000001)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> dict:
        replies = [ToolCall("text.word_count", {"text": "one two"}), Text("Two words.")]
        async with serving_delivery(settings, root, replies=replies) as api:
            session = await open_session(api)
            run_id, view = await _ask(api, session, "Count these words: one two", "k-run")
            [run] = await fetch(api.host, "SELECT status, limit_reason FROM runs WHERE client_id = :c AND run_id = :r",
                                c=api.kernel.host.settings.client_id, r=run_id)
            desk = (await api.client.get("/api/staff-desk", headers=BOB)).json()
            return {"view": view, "run": run, "desk": desk}

    seen = on_the_host(root, scenario())
    assert (seen["run"]["status"], seen["run"]["limit_reason"]) == ("limit_reached", "budget"), seen["run"]
    assert seen["view"]["state"] == "failed" and "failure" not in seen["view"], "a per-run stop keeps the generic sentence"
    assert seen["desk"].get("day_limit") is None, "and tells the owner nothing about the day"


@postgres
def test_a_start_on_a_build_with_a_higher_limit_lets_the_stopped_agent_answer_again_today(
        api_db: PgSchema, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """The host's start moves today's deployment row to the day limit of the build it serves (hosts/day_limit.py
    `follow_started_build`): the agent stopped at USD 1.00 answers again under a build of USD 2.00, nothing spent is touched, the
    notice clears, and a second start on the same build changes nothing."""
    import logging
    from contextlib import asynccontextmanager

    import httpx
    from test_api import key_secrets, token_values
    from agentogami.hosts.__main__ import serve
    from agentogami.hosts.client import load_client
    from agentogami.hosts.day_limit import day_limit_today
    from agentogami.hosts.wiring import kernel_factory
    from agentogami.testing.census.models import CensusTransport

    root = _root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    edit_yaml(root / "agent.yaml", lambda raw: raw["budget"].update(per_deployment_day=2.00))   # the new build: USD 2.00 a day

    async def start(plant: bool) -> dict:
        seen: dict = {}
        async with httpx.AsyncClient(transport=CensusTransport("anthropic", [])) as http:
            factory = kernel_factory(load_client(root, "dev"), http_client=http)

            @asynccontextmanager
            async def kernel(host):
                async with factory(host) as built:
                    client = built.host.settings.client_id
                    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                    if plant:   # what the version before left today: USD 1.00 a day, all of it spent
                        async with built.host.engine.begin() as connection:
                            await connection.execute(tables.budget_scopes.insert().values(
                                client_id=client, tenant_id="*", kind="deployment", key=client, period=today, currency="USD",
                                allowance=DAY_LIMIT_MICRO, settled=DAY_LIMIT_MICRO, held=0, model_requests=0, tool_calls=0))
                    seen["kernel"] = built
                    yield built
                    [seen["row"]] = await fetch(built.host, "SELECT allowance, settled, held FROM budget_scopes WHERE "
                                                "client_id = :c AND kind = 'deployment' AND period = :d", c=client, d=today)

            stop = asyncio.Event()
            task = asyncio.get_running_loop().create_task(serve(settings, stop, secrets=key_secrets(**token_values()), kernel=kernel))
            deadline = asyncio.get_running_loop().time() + 30
            while not any("host ready" in r.getMessage() for r in caplog.records):
                assert not task.done(), f"serve ended before it was ready: {task.exception()!r}"
                assert asyncio.get_running_loop().time() < deadline, "no ready line in 30 s"
                await asyncio.sleep(0.05)
            from agentogami.contracts import Principal, PrincipalKind
            staff = Principal(client_id=seen["kernel"].host.settings.client_id, tenant_id="t1", subject_id="u2", kind=PrincipalKind.USER, scopes=frozenset())
            seen["notice"] = await day_limit_today(seen["kernel"], staff)
            stop.set()
            await asyncio.wait_for(task, 30)
        return seen

    with caplog.at_level(logging.INFO, logger="agentogami"):
        first = on_the_host(root, start(plant=True))
        moved = [r.getMessage() for r in caplog.records if "follows the started build" in r.getMessage()]
        caplog.clear()
        again = on_the_host(root, start(plant=False))
        moved_again = [r.getMessage() for r in caplog.records if "follows the started build" in r.getMessage()]
    assert (first["row"]["allowance"], first["row"]["settled"], first["row"]["held"]) == (2_000_000, DAY_LIMIT_MICRO, 0)
    assert len(moved) == 1 and first["notice"] is None, "it answers again today, and the notice is gone"
    assert again["row"] == first["row"] and moved_again == [], "a second start on the same build changes nothing"
