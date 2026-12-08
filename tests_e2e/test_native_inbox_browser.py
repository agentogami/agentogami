"""T05.28b: real native API + Postgres behind the actual shared-card journey.

Reuses test_terminal_questions_browser's native ASGI/loopback pattern, never
the legacy backend or a substitute approval/admission implementation.
"""
import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys

LANE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LANE / "tests/hosts"))

import pytest
import uvicorn
from sqlalchemy import select, update
from test_api import ALICE, ALICE_TOKEN, BOB_TOKEN, Clock, api_db, no_network, on_the_host, serving
from test_native_inbox import FAILED, QUESTION, approval_client, complete, rate_answer, register_quality_workspaces, weekly_events
from wiring_harness import edit_yaml, settings_for

from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.product import ProductServices
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall

pytest_plugins = ("agentogami.testing.pytest_plugin",)
pytestmark = [pytest.mark.postgres, pytest.mark.ring3]


def test_native_inbox_browser_decision_escape_stale_expiry_and_lost_question_reply(api_db, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("ibn")
    root = approval_client(tmp_path)
    edit_yaml(root / "deploy/dev.yaml", lambda deploy: [entry.update(client_staff=True) for entry in deploy["identity"]["tokens"]
        if entry["user"] == "u1"])   # the owner is client staff, so the review-set count shows
    clock = Clock()
    clock.now = datetime.now(timezone.utc)
    model = CensusTransport("anthropic", [
        *[ToolCall("text.word_count", {"text": "private words"}) for _ in range(3)],
        ToolCall("final_result", QUESTION), Text("Approved action completed."),
        Text("Denied action completed."), Text("Native inbox reply saved."),
    ])

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root, model=model, clock=clock, products=ProductServices(root / "workspaces")) as api:
            workspaces = []
            async def named_workspace():
                response = await api.client.post("/api/workspaces", headers=ALICE, json={})
                assert response.status_code == 201, response.text
                workspace = response.json()["workspace_id"]
                renamed = await api.client.put(f"/api/workspaces/{workspace}/name", headers=ALICE,
                    json={"name": "Report assistant"})
                assert renamed.status_code == 200, renamed.text
                workspaces.append(workspace)
                return workspace

            for suffix, description in [("approve", "Count report words"), ("stale", "Count changed words"),
                                        ("expiry", "Count expiring words")]:
                workspace = await named_workspace()
                run_id = await complete(api, ALICE, f"brain:{workspace}", "inbox-native-" + suffix)
                async with api.host.engine.begin() as connection:
                    await connection.execute(update(tables.operations).where(tables.operations.c.run_id == run_id).values(
                        description=description))
            question_workspace = await named_workspace()
            question_session = f"brain:{question_workspace}"
            source = await complete(api, ALICE, question_session, "inbox-native-question-worker")
            # 04.99 / 05.55: this agent's weekly check fails two questions and three rated answers wait for review.
            actor = (await (await authenticator_for(api.kernel)).current(api.host.settings.client_id, "t1", "u1")).principal
            await asyncio.to_thread(weekly_events, ProductServices(root / "workspaces"), actor, question_workspace,
                [item["name"] for item in FAILED])
            await register_quality_workspaces(api, (question_workspace, "u1"))
            for number in range(3):
                await rate_answer(api, f"inbox-rated-{number}", "down", question_workspace, "u1")
            app = create_app(api.kernel, await authenticator_for(api.kernel))
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
                server_task = asyncio.create_task(server.serve(sockets=[listener]))
                process = communicate_task = worker_task = None
                try:
                    for _ in range(500):
                        if server.started:
                            break
                        if server_task.done():
                            await server_task
                        await asyncio.sleep(0.01)
                    assert server.started

                    async def finish_turns():
                        while True:
                            for lease in await api.kernel.runtime.claim("inbox-native-browser-worker", 10):
                                await api.kernel.runtime.execute(lease)
                            await asyncio.sleep(0.05)

                    worker_task = asyncio.create_task(finish_turns())
                    env = {**os.environ, "INBOX_NATIVE_BASE": f"http://127.0.0.1:{listener.getsockname()[1]}",
                        "INBOX_NATIVE_TOKEN": ALICE_TOKEN, "INBOX_NATIVE_OTHER_TOKEN": BOB_TOKEN, "INBOX_NATIVE_QUESTION": source,
                        "INBOX_NATIVE_WORKSPACES": json.dumps(workspaces), "INBOX_NATIVE_CHECKS": question_workspace,
                        "INBOX_NATIVE_TIME": clock.now.isoformat()}
                    process = subprocess.Popen([shutil.which("node"), "node_modules/@playwright/test/cli.js", "test",
                        "--config", "inbox-native.playwright.config.ts", "--output", str(LANE / (
                            ".tmp-0528-browser-" + os.environ.get("INBOX_BROWSER_EVIDENCE_LABEL", "candidate") + "-artifacts"))], cwd=LANE / "ui", env=env,
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                    communicate_task = asyncio.create_task(asyncio.to_thread(process.communicate))
                    output, _ = await asyncio.wait_for(asyncio.shield(communicate_task), timeout=180)
                    print(output.decode("utf-8", errors="replace"))
                    assert process.returncode == 0, output.decode("utf-8", errors="replace")
                    async with api.host.engine.connect() as connection:
                        rows = (await connection.execute(select(tables.runs.c.mode, tables.runs.c.input).where(
                            tables.runs.c.session_id == question_session))).mappings().all()
                    assert len(rows) == 2 and {row["mode"] for row in rows} == {"chat"}
                    assert sum(row["input"] == "Keep this exact answer" for row in rows) == 1
                    assert len(model.requests) == 7
                finally:
                    if process is not None and process.returncode is None:
                        process.kill()
                    if communicate_task is not None:
                        await communicate_task
                    if worker_task is not None:
                        worker_task.cancel()
                        await asyncio.gather(worker_task, return_exceptions=True)
                    server.should_exit = True
                    await server_task
    on_the_host(root, scenario())
