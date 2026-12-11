"""A chat message whose run failed for a fixed reason the owner can fix (the agent's own provider key is missing, the provider
refused the key, the model settings cannot run here) says so to the agent's own team, and never to the public.

- **Team chat** (a member the platform names, beside this agent's gateway secret): `GET /widget/v1/runs/{id}` carries
  `failure: <the registry's reason code>`; Studio's team chat shows that reason's sentence (and the owner a link to the settings).
- **Public chat** (an anonymous visitor): the same failed run carries only `failure: "unavailable"`, one neutral word for "this agent
  cannot answer right now". Nothing in the body names a key, a provider or the reason code (attack: the visitor reads the whole body).
- A run that failed for any other reason carries no `failure` on either side (the page keeps its "please try again").
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import pytest
from delivery_harness import PUBLIC_KEY, serving_delivery
from test_api import api_db, fetch, on_the_host  # noqa: F401
from test_delivery_content_filter import fail_the_run, working
from test_delivery_widget import auth, open_session
from test_team_chat_agent import DIGEST, GATEWAY_SECRET, platform, team_client
from wiring_harness import settings_for

from delivery_harness import delivery_client
from agentogami.testing.census import Error
from agentogami.testing.db import PgSchema

postgres = pytest.mark.postgres
OWN_KEY_GONE = Error(401, "No active BYOK credential configured. Check Models & Providers.", code="byok_key_unavailable")


async def settled(api, run_id: str, headers: dict) -> dict:
    for _ in range(300):
        view = await api.client.get(f"/widget/v1/runs/{run_id}", headers=headers)
        assert view.status_code == 200, view.text
        if view.json()["state"] in {"done", "failed"}:
            return view.json()
        await asyncio.sleep(0.05)
    raise AssertionError("the run never settled")


async def failed_reasons(api) -> list:
    rows = await fetch(api.host, "SELECT payload FROM outbox_events WHERE type = 'run.failed' AND client_id = :c",
                       c=api.kernel.host.settings.client_id)
    return [row["payload"].get("reason") for row in rows]


@postgres
def test_a_team_member_is_told_the_own_key_reason_of_a_failed_message(api_db: PgSchema, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AGENTOGAMI_DEVELOPER_GATEWAY_SHA256", DIGEST)
    assert GATEWAY_SECRET
    root = team_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> dict:
        async with serving_delivery(settings, root, replies=[OWN_KEY_GONE, OWN_KEY_GONE]) as api:
            session = await api.client.post("/widget/v1/session", headers=platform(), json={"public_key": PUBLIC_KEY})
            headers = platform(token=session.json()["token"])
            sent = await api.client.post("/widget/v1/messages", headers=headers, json={"input": "hi team", "request_key": "k-1"})
            assert sent.status_code in (200, 202), sent.text
            async with working(api.kernel):
                view = await settled(api, sent.json()["run_id"], headers)
            return {"view": view, "reasons": await failed_reasons(api)}

    seen = on_the_host(root, scenario())
    assert seen["reasons"] == ["byok_key_unavailable"], "the run's own record names the reason"
    assert seen["view"]["state"] == "failed" and seen["view"]["failure"] == "byok_key_unavailable"


@postgres
def test_a_public_visitor_is_never_told_that_the_owners_key_is_missing(api_db: PgSchema, tmp_path: Path) -> None:
    root = delivery_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> dict:
        async with serving_delivery(settings, root, replies=[OWN_KEY_GONE, OWN_KEY_GONE]) as api:
            session = await open_session(api)
            sent = await api.client.post("/widget/v1/messages", headers=auth(session), json={"input": "hello", "request_key": "k-1"})
            async with working(api.kernel):
                view = await settled(api, sent.json()["run_id"], auth(session))
            return {"view": view, "reasons": await failed_reasons(api)}

    seen = on_the_host(root, scenario())
    assert seen["reasons"] == ["byok_key_unavailable"], "the reason is recorded for the owner, not shown to the visitor"
    view = seen["view"]
    assert view["state"] == "failed" and view["failure"] == "unavailable"
    text = json.dumps(view).lower()
    for word in ("byok", "key", "provider", "credential", "models", "owner"):
        assert word not in text, word


@postgres
@pytest.mark.parametrize("team", [False, True])
def test_a_message_that_failed_for_another_reason_carries_no_failure_word(api_db: PgSchema, tmp_path: Path, monkeypatch,
                                                                          team: bool) -> None:
    monkeypatch.setenv("AGENTOGAMI_DEVELOPER_GATEWAY_SHA256", DIGEST)
    root = team_client(tmp_path) if team else delivery_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> dict:
        async with serving_delivery(settings, root, replies=[]) as api:
            if team:
                session = await api.client.post("/widget/v1/session", headers=platform(), json={"public_key": PUBLIC_KEY})
                headers = platform(token=session.json()["token"])
            else:
                headers = auth(await open_session(api))
            sent = await api.client.post("/widget/v1/messages", headers=headers, json={"input": "hello", "request_key": "k-1"})
            await fail_the_run(api)
            return await settled(api, sent.json()["run_id"], headers)

    view = on_the_host(root, scenario())
    assert view["state"] == "failed" and "failure" not in view
