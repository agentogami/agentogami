"""A typed agent's answer on the public channels (`AgentSpec.output`; hosts/delivery_widget.py `answer_hold`,
hosts/delivery_openai.py): held whole until the run ends, so a first attempt that failed the schema check is never shown.

Through the real routes, the real kernel and the scripted model: the first answer is a JSON object longer than both holds
(600 characters on `/v1`, 200 on the page) that breaks the schema; the kernel asks again and the second answer matches."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from delivery_harness import PUBLIC_KEY, SITE, delivery_client, serving_delivery, viewer_attached, working
from test_api import ALICE, api_db, no_network, on_the_host  # noqa: F401
from wiring_harness import edit_yaml, settings_for

from agentogami.hosts.delivery_widget import ANSWER_HOLD_CHARS, OPENAI_HOLD_CHARS, AnswerFilter, answer_hold
from agentogami.testing.census.models import Text
from agentogami.testing.db import PgSchema

postgres = pytest.mark.postgres

SCHEMA = {
    "type": "object",
    "required": ["number", "total", "lines"],
    "properties": {
        "number": {"type": "string"},
        "total": {"type": "number"},
        "lines": {"type": "array", "items": {"type": "object", "properties": {"text": {"type": "string"}}}},
    },
}
# Over both holds, and wrong: `total` is text. Every line is valid JSON on its own, so a client that joined what left of it
# would hold a JSON object that only looks right.
FIRST = json.dumps({"number": "INV-7", "total": "FIRST-ATTEMPT", "lines": [{"text": f"line {n} " + "x" * 40} for n in range(14)]})
RIGHT = json.dumps({"number": "INV-7", "total": 120.5, "lines": [{"text": "one"}, {"text": "two"}]})


def typed_client(tmp_path: Path, **more) -> Path:
    root = delivery_client(tmp_path, **more)
    edit_yaml(root / "agent.yaml", lambda spec: spec.update(output={"schema": SCHEMA}))
    return root


def sse_chunks(body: str) -> list[object]:
    out: list[object] = []
    for block in body.split("\n\n"):
        if block.startswith("data: "):
            payload = block[6:]
            out.append("[DONE]" if payload == "[DONE]" else json.loads(payload))
    return out


def test_the_first_attempt_is_longer_than_both_holds() -> None:
    assert len(FIRST) > OPENAI_HOLD_CHARS > ANSWER_HOLD_CHARS


def test_a_typed_agents_answer_filter_lets_no_text_leave_and_any_other_agent_keeps_its_hold() -> None:
    from types import SimpleNamespace
    shown = AnswerFilter(answer_hold(SimpleNamespace(output=object()), OPENAI_HOLD_CHARS))
    frames = [f'event: delta\ndata: {json.dumps({"kind": "text", "text": FIRST[i:i + 50]})}\n\n'.encode()
              for i in range(0, len(FIRST), 50)]
    assert [item for frame in frames for item in shown.feed(frame) if item[0] in ("answer", "retract")] == []
    assert answer_hold(SimpleNamespace(output=None), OPENAI_HOLD_CHARS) == OPENAI_HOLD_CHARS
    assert answer_hold(SimpleNamespace(output=None), ANSWER_HOLD_CHARS) == ANSWER_HOLD_CHARS


@postgres
def test_openai_stream_of_a_typed_answer_that_failed_once_joins_to_the_valid_json(api_db: PgSchema, tmp_path: Path) -> None:
    root = typed_client(tmp_path, widget=False)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text(FIRST), Text(RIGHT)]) as api:
            task = asyncio.create_task(api.client.post("/v1/chat/completions", headers=ALICE, json={
                "model": "any", "messages": [{"role": "user", "content": "read the invoice"}], "user": "a", "stream": True}))
            await viewer_attached(api)   # a live preview has no replay: the request is attached before the worker starts
            async with working(api.kernel):
                return await asyncio.wait_for(task, 60)

    response = on_the_host(root, scenario())
    chunks = sse_chunks(response.text)
    assert response.status_code == 200 and chunks[-1] == "[DONE]"
    content = "".join(c["choices"][0]["delta"].get("content") or "" for c in chunks if isinstance(c, dict) and "choices" in c)
    assert json.loads(content) == json.loads(RIGHT) and content == RIGHT, "the streamed content joins to the valid JSON alone"
    assert "FIRST-ATTEMPT" not in response.text, "no byte of the failed attempt left"
    assert not any(isinstance(c, dict) and c.get("x_agentogami", {}).get("retract") for c in chunks), "nothing to withdraw"
    assert chunks[-2]["x_agentogami"]["status"] == "completed"


@postgres
def test_chat_page_stream_of_a_typed_answer_that_failed_once_shows_only_the_saved_answer(api_db: PgSchema, tmp_path: Path) -> None:
    root = typed_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text(FIRST), Text(RIGHT)]) as api:
            session = await api.client.post("/widget/v1/session", json={"public_key": PUBLIC_KEY}, headers={"Origin": SITE})
            auth = {"Authorization": f"Bearer {session.json()['token']}", "Origin": SITE}
            sent = await api.client.post("/widget/v1/messages", headers=auth, json={"input": "read the invoice", "request_key": "k-1"})
            run_id = sent.json()["run_id"]
            viewer = asyncio.create_task(api.client.get(f"/widget/v1/runs/{run_id}/events", headers=auth))
            await viewer_attached(api, run_id)
            async with working(api.kernel):
                events = await asyncio.wait_for(viewer, 60)
                state = await api.client.get(f"/widget/v1/runs/{run_id}", headers=auth)
            return events, state

    events, state = on_the_host(root, scenario())
    assert "FIRST-ATTEMPT" not in events.text, "no byte of the failed attempt reached the page"
    assert "event: answer" not in events.text and "event: retract" not in events.text, "no live text at all"
    assert state.json()["answer"] == RIGHT
