"""`agentogami run` (hosts/dev_chat.py): a chat in the terminal with the dev host, through its real routes.

Offline: the model is a scripted transport and the dev host listens on loopback only. The attack: `run` sends the dev token
to no address but this machine's. And: a missing or refused token ends the chat in one line; `run` chats through the real
routes of a host served as `agentogami dev` serves it, and an approval it asks for is decided through the real approval
route, bound to the digest of the action it showed (the dev person's answer, recorded as theirs).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool
from test_cli_dev import FAKE_KEY, KEY_VARIABLE, _settings, new_project, restored_path

from agentogami.adapters.secrets import EnvSecretResolver
from agentogami.hosts import cli
from agentogami.hosts.__main__ import serve
from agentogami.hosts.client import load_client, put_client_on_path
from agentogami.hosts.dev import DEV_USER, DevSecrets, dev_checks, dev_client, dev_delivery, migrate_dev, write_token
from agentogami.hosts.dev_chat import DEFAULT_URL, ChatRefused, chat
from agentogami.hosts.wiring import kernel_factory
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import PgSchema, isolated_schema, run_async

postgres = pytest.mark.postgres


def test_run_parses_and_defaults_to_the_hosts_own_address() -> None:
    assert cli._parser().parse_args(["run"]).url == DEFAULT_URL
    assert cli._parser().parse_args(["run", "--url", "http://127.0.0.1:8010"]).url == "http://127.0.0.1:8010"


def test_run_takes_no_argument(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["run", "extra"]) == 2
    assert "Traceback" not in capsys.readouterr().err


@pytest.mark.parametrize("url", ["http://example.com:8000", "https://10.1.2.3", "ftp://127.0.0.1"])
def test_run_sends_the_token_only_to_this_machine(tmp_path: Path, url: str) -> None:
    write_token(tmp_path, "t" * 43)

    def refuse(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"run sent a request to {request.url}")

    with pytest.raises(ChatRefused, match="local dev host"):
        chat(tmp_path, url, ask=lambda prompt: "hi", say=lambda line: None, transport=httpx.MockTransport(refuse))


def test_run_without_a_dev_token_says_to_start_dev(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                   capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.chdir(tmp_path)
    assert cli.main(["run"]) == 2
    err = capsys.readouterr().err
    assert "start `agentogami dev` in this folder first" in err and "Traceback" not in err


def test_run_with_a_refused_token_ends_in_one_line(tmp_path: Path) -> None:
    write_token(tmp_path, "t" * 43)
    answers = httpx.MockTransport(lambda request: httpx.Response(401, json={"detail": "unauthorized"}))
    with pytest.raises(ChatRefused, match="refused the token") as refused:
        chat(tmp_path, ask=lambda prompt: "hello", say=lambda line: None, transport=answers)
    assert "t" * 43 not in str(refused.value)



def _with_an_asking_tool(root: Path) -> None:
    """The project on the act profile with one more tool, `probe.asks`, a READ that asks on every call, and a reviewer role
    the dev person holds (every role of the policy)."""
    (root / "asking_tools.py").write_text('''from pydantic import BaseModel

from agentogami.api import ALWAYS, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool


class NoArgs(BaseModel):
    pass


@tool(ToolSpec(name="probe.asks", version="1", input_model=NoArgs, effect=EffectClass.READ,
               scopes=frozenset({"probe.read"}), approval=ALWAYS))
async def asks(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    return ToolOutcome.success(receipt=None, model_result="the probe says 42")
''', encoding="utf-8")
    data = yaml.safe_load((root / "agent.yaml").read_text())
    data["profile"] = "act"
    data["tools"]["modules"] = ["asking_tools"]
    data["policy"] = {"roles": {"reviewer": ["probe.read"]},
                      "approvals": {"probe.asks": {"reviewers": {"role": "reviewer"}}}}
    (root / "agent.yaml").write_text(yaml.safe_dump(data, sort_keys=False))


def _chat_with_the_dev_host(schema: PgSchema, tmp_path: Path, root: Path, script: list[Any], typed: list[str],
                            caplog: pytest.LogCaptureFixture) -> tuple[list[str], str, str, list[dict[str, Any]]]:
    """Migrate a fresh schema with dev's migration, serve the project as dev serves it (its client, its resolver, its
    delivery) on a loopback port, and chat with `run` over that socket. Returns what run printed, the token and the log."""
    token = "dev-token-for-this-chat-0b9d7c6e5a4f6f1c0e9d2b7a4c58a1e3"
    printed: list[str] = []
    with isolated_schema(schema.url) as fresh, restored_path():
        settings = _settings(fresh, tmp_path, root)
        put_client_on_path(root)
        client = dev_client(load_client(root, "dev"), settings.client_id)
        secrets = DevSecrets(token, EnvSecretResolver({KEY_VARIABLE: FAKE_KEY}))
        dev_checks(settings)
        write_token(root, token)
        answers = iter(typed)

        def ask(prompt: str) -> str:
            printed.append(prompt)
            try:
                return next(answers)
            except StopIteration:
                raise EOFError from None

        async def scenario() -> int:
            await migrate_dev(settings, client, secrets)
            stop = asyncio.Event()
            async with httpx.AsyncClient(transport=CensusTransport("anthropic", script)) as http:
                task = asyncio.get_running_loop().create_task(serve(
                    settings, stop, secrets=secrets, kernel=kernel_factory(client, http_client=http),
                    delivery=dev_delivery(client)))
                try:
                    deadline = asyncio.get_running_loop().time() + 30
                    while True:
                        lines = [r.getMessage() for r in caplog.records if "host ready" in r.getMessage()]
                        if lines:
                            break
                        assert not task.done(), f"the host ended: {task.exception()!r}"
                        assert asyncio.get_running_loop().time() < deadline, "no ready line"
                        await asyncio.sleep(0.05)
                    url = re.search(r"API on (http://127\.0\.0\.1:\d+)$", lines[0]).group(1)
                    return await asyncio.to_thread(chat, root, url, ask=ask, say=printed.append,
                                                   sleep=lambda seconds: time.sleep(0.05))
                finally:
                    stop.set()
                    await asyncio.wait_for(task, 20)

        with caplog.at_level(logging.INFO):
            assert run_async(scenario()) == 0
        log = "\n".join(record.getMessage() for record in caplog.records)
        engine = create_engine(fresh.url, poolclass=NullPool)
        try:
            with engine.connect() as connection:
                approvals = [dict(row._mapping) for row in connection.execute(text(
                    "SELECT a.status, a.decided_by, a.digest = o.digest AS bound FROM approvals a "
                    "JOIN operations o ON o.approval_id = a.approval_id"))]
        finally:
            engine.dispose()
    return printed, token, log, approvals


@postgres
def test_run_chats_through_the_real_routes_of_the_dev_host(pg_schema: PgSchema, tmp_path: Path,
                                                           caplog: pytest.LogCaptureFixture) -> None:
    root = new_project(tmp_path)
    script = [ToolCall("text.word_count", {"text": "one two three"}), Text("It has 3 words.")]
    printed, token, log, approvals = _chat_with_the_dev_host(
        pg_schema, tmp_path, root, script, ["How many words are in 'one two three'?"], caplog)
    assert "agent> It has 3 words." in printed, printed
    assert approvals == []
    assert token not in "\n".join(printed) and token not in log


@postgres
def test_an_approval_asked_in_run_goes_through_the_real_approval_route(pg_schema: PgSchema, tmp_path: Path,
                                                                        caplog: pytest.LogCaptureFixture) -> None:
    root = new_project(tmp_path)
    _with_an_asking_tool(root)
    script = [ToolCall("probe.asks", {}), Text("The probe says 42.")]
    printed, token, log, approvals = _chat_with_the_dev_host(
        pg_schema, tmp_path, root, script, ["Read the probe, please.", "y"], caplog)
    assert any(line.startswith("The agent asks to run probe.asks") for line in printed), printed
    assert "Approve? [y/N] " in printed and "approved" in printed
    assert "agent> The probe says 42." in printed, printed
    assert approvals == [{"status": "consumed", "decided_by": DEV_USER, "bound": True}], "approved by the person, then used by the call"
    assert token not in "\n".join(printed) and token not in log


def test_a_failed_run_says_its_fixed_reason_in_run(pg_schema: PgSchema, tmp_path: Path,
                                                    caplog: pytest.LogCaptureFixture) -> None:
    """Found on a real terminal walk: a typed agent whose answer never matched its schema printed only "the run ended
    failed", and the reason (`output_invalid`) was in the host's log alone. `run` reads the failed run's own events once
    and adds the kernel's fixed reason code, never a provider's or the model's words."""
    root = new_project(tmp_path)
    with (root / "agent.yaml").open("a", encoding="utf-8") as spec:
        spec.write("output:\n  schema:\n    type: object\n    properties:\n      km: { type: number }\n"
                   "    required: [km]\n    additionalProperties: false\n")
    wrong = Text('{"km": "a secret word of the model"}')
    printed, token, log, _ = _chat_with_the_dev_host(pg_schema, tmp_path, root, [wrong] * 6, ["How far is it?"], caplog)
    assert "the run ended failed (output_invalid)" in printed, printed
    assert "a secret word of the model" not in "\n".join(printed)
    assert token not in "\n".join(printed) and token not in log
