"""Real native admission/visibility/storage behind the lost-response UI journey."""
import asyncio
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys

# Reuse the native API's isolated-schema/scripted-model fixture, never the
# legacy offline platform or an independently assembled admission path.
LANE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LANE / "tests/hosts"))

import pytest
import uvicorn
from sqlalchemy import select
from test_api import ALICE, ALICE_TOKEN, Clock, api_client, api_db, no_network, on_the_host, serving, start
from wiring_harness import settings_for

from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall

pytest_plugins = ("agentogami.testing.pytest_plugin",)
pytestmark = [pytest.mark.postgres, pytest.mark.ring3]


def test_terminal_question_native_browser_recovers_admitted_lost_reply_after_reload(api_db, tmp_path):
    root = api_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    lane = LANE
    question = {"questions": [{"question": "Where?", "choices": ["Staging", "Production"], "multi_select": False}]}
    model = CensusTransport("anthropic", [ToolCall("final_result", question), Text("Native recovered answer.")])

    async def scenario():
        async with serving(settings, root, model=model, clock=Clock()) as api:
            source = (await start(api, ALICE, "browser-lost-reply", mode="chat")).json()["run_id"]
            [lease] = await api.kernel.runtime.claim("browser-question-worker", 1)
            await api.kernel.runtime.execute(lease)
            app = create_app(api.kernel, await authenticator_for(api.kernel))
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen()
                server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
                server_task = asyncio.create_task(server.serve(sockets=[listener]))
                process = None
                communicate_task = None
                worker_task = None
                try:
                    for _ in range(500):
                        if server.started:
                            break
                        if server_task.done():
                            await server_task
                        await asyncio.sleep(0.01)
                    assert server.started, "the native loopback API did not start"

                    async def finish_successor():
                        while True:
                            leases = await api.kernel.runtime.claim("browser-answer-worker", 1)
                            if leases:
                                [lease] = leases
                                await api.kernel.runtime.execute(lease)
                                return lease.run_id
                            await asyncio.sleep(0.05)

                    worker_task = asyncio.create_task(finish_successor())
                    env = {**os.environ, "QUESTION_NATIVE_BASE": f"http://127.0.0.1:{listener.getsockname()[1]}",
                        "QUESTION_NATIVE_SOURCE": source, "QUESTION_NATIVE_TOKEN": ALICE_TOKEN}
                    process = subprocess.Popen([shutil.which("node"),
                        "node_modules/@playwright/test/cli.js", "test", "--config", "questions-native.playwright.config.ts",
                        "--output", str(lane / (".tmp-0515-" + os.environ.get(
                            "QUESTION_BROWSER_EVIDENCE_LABEL", "fix-native-browser") + "-artifacts"))],
                        cwd=lane / "ui", env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                    # The database test loop is Windows SelectorEventLoop;
                    # subprocess pipes must be drained without its subprocess API.
                    communicate_task = asyncio.create_task(asyncio.to_thread(process.communicate))
                    output, _ = await asyncio.wait_for(asyncio.shield(communicate_task), timeout=120)
                    print(output.decode("utf-8", errors="replace"))
                    assert process.returncode == 0, output.decode("utf-8", errors="replace")
                    successor = await asyncio.wait_for(worker_task, timeout=10)
                    async with api.host.engine.connect() as connection:
                        records = (await connection.execute(select(tables.runs.c.run_id, tables.runs.c.mode,
                            tables.runs.c.input).where(tables.runs.c.session_id == "browser-lost-reply"))).mappings().all()
                    assert {row["run_id"] for row in records} == {source, successor}
                    assert {row["mode"] for row in records} == {"chat"}
                    assert next(row["input"] for row in records if row["run_id"] == successor) == "Keep this exact answer 🌍"
                    assert len(model.requests) == 2
                finally:
                    if process is not None and process.returncode is None:
                        process.kill()
                    if communicate_task is not None:
                        await communicate_task
                    if worker_task is not None and not worker_task.done():
                        worker_task.cancel()
                        await asyncio.gather(worker_task, return_exceptions=True)
                    server.should_exit = True
                    await server_task
    on_the_host(root, scenario())
