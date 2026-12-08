"""A visitor asked for a refund, the agent handed the conversation to a person
(`hand_off_to_person`, a card in the client team's Inbox), the run waited for that card, and the widget door answered NOTHING: for a
website visitor a dead end (they wrote, and nothing came back).

A run that waits for the client's team (a hand-off or a write's approval) answers one fixed sentence on the widget and the public
chat page: a person was asked, the answer comes here. It never says anything was done, and a run that pauses again answers the
same one sentence, never two."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from sqlalchemy import text
from delivery_harness import delivery_client, serving_delivery, widget_block
from test_api import api_db, on_the_host  # noqa: F401
from test_delivery_openai import mine
from test_delivery_widget import auth, open_session
from wiring_harness import settings_for

from agentogami.hosts.run_refusal import WAITING_ENGLISH, WAITING_PERSIAN
from agentogami.testing.db import PgSchema

postgres = pytest.mark.postgres

# the three outside cases of the live run, verbatim
REFUNDS = ("My payment for order 1137 failed but my bank took the money. Can you refund me?", "I want my money back.",
           "Please refund order 97002.")


async def _set(api, run_id: str, status: str) -> None:
    async with api.host.engine.begin() as connection:
        await connection.execute(text("UPDATE runs SET status = :s WHERE run_id = :r"), {"s": status, "r": run_id})


async def _waiting_views(api, question: str, key: str, pauses: int = 1) -> list[dict]:
    """The widget's view of a run of `question` each time it waits for the team (a hand-off card), `pauses` times."""
    session = await open_session(api)
    sent = await api.client.post("/widget/v1/messages", headers=auth(session), json={"input": question, "request_key": key})
    run_id = sent.json()["run_id"]
    for _ in range(300):
        if any(row["run_id"] == run_id for row in await mine(api, "SELECT run_id FROM runs")):
            break
        await asyncio.sleep(0.02)
    views = []
    for _ in range(pauses):
        await _set(api, run_id, 'waiting_approval')
        views.append((await api.client.get(f"/widget/v1/runs/{run_id}", headers=auth(session))).json())
        await _set(api, run_id, 'running')
    return views


@postgres
def test_a_visitor_whose_run_waits_for_the_team_is_told_so_and_nothing_is_claimed_done(api_db: PgSchema, tmp_path: Path) -> None:
    root = delivery_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving_delivery(settings, root, replies=[]) as api:
            return [(await _waiting_views(api, question, f'k-{index}'))[0] for index, question in enumerate(REFUNDS)]

    for view in on_the_host(root, scenario()):
        assert view['state'] == 'waiting' and view['answer'] == WAITING_ENGLISH, view
        lowered = view['answer'].lower()
        assert not any(word in lowered for word in ('refunded', 'approved', 'done', 'changed', 'cancelled', 'taken over')), lowered


@postgres
def test_a_run_that_pauses_twice_answers_the_one_sentence_each_time(api_db: PgSchema, tmp_path: Path) -> None:
    root = delivery_client(tmp_path, widget=widget_block(language='fa'))
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving_delivery(settings, root, replies=[]) as api:
            return await _waiting_views(api, REFUNDS[1], 'k-twice', pauses=2)

    first, second = on_the_host(root, scenario())
    assert first['answer'] == second['answer'] == WAITING_PERSIAN, (first, second)
    assert second['answer'].count(WAITING_PERSIAN) == 1
