"""The 05.53 delivery tests' harness: a client folder with a delivery file, the host and kernel on it, and a worker.

`delivery_client` copies the example client (as `test_api.api_client` does) and writes `deploy/dev.delivery.yaml`;
`serving_delivery` is `test_api.serving` with the widget's secrets in the resolver; `working` runs the claim/execute
loop of a host's worker for the length of a block, so a request that waits for its run (the OpenAI endpoint, the chat
page) is answered.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import yaml
from test_api import Api, api_client, fetch, token_values
from wiring_harness import edit_yaml, key_secrets, new_id

from agentogami.adapters.secrets import variable_for
from agentogami.contracts import SecretRef
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client, put_client_on_path
from agentogami.hosts.settings import HostSettings
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport

PUBLIC_KEY = "pk_test_0123456789abcdef"
SESSION_SECRET = "session-secret-6f1c0e9d2b7a4c58a1e3f0b9d7c6e5a4"
IDENTITY_SECRET = "identity-secret-0b9d7c6e5a4f6f1c0e9d2b7a4c58a1e3"
OTHER_IDENTITY_SECRET = "identity-secret-other-c58a1e3f0b9d7c6e5a46f1c0e9d2b7"
SITE = "https://shop.example.com"
CHAT_PAGE = "http://127.0.0.1:8080"
EVIL = "https://evil.example.net"


def secret_values() -> dict[str, str]:
    return {
        variable_for(SecretRef(secret="widget/session")): SESSION_SECRET,
        variable_for(SecretRef(secret="widget/identity")): IDENTITY_SECRET,
    }


def widget_block(**more: Any) -> dict[str, Any]:
    block: dict[str, Any] = {
        "public_key": PUBLIC_KEY, "allowed_origins": [SITE, CHAT_PAGE], "account": "t1", "scopes": ["text.read"],
        "session_secret": {"secret": "widget/session"}, "identity_secret": {"secret": "widget/identity"},
    }
    block.update(more)
    return block


def delivery_client(tmp_path: Path, *, widget: dict[str, Any] | None | bool = True, docs: bool = True,
                    openai: bool = True, audience: str | None = None, channels: tuple[str, ...] | None = None,
                    file: bool = True, **more: Any) -> Path:
    """The example client with the API token table, `channels` in the deploy file, an `audience` in the spec, and a
    delivery file. `widget=False` leaves the widget out; a dict replaces the default widget block."""
    root = api_client(tmp_path)
    if widget is True:
        widget = widget_block()
    if channels is None:
        channels = ("public_widget",) if widget else ()
    if channels:
        edit_yaml(root / "deploy" / "dev.yaml", lambda deploy: deploy.update(channels=list(channels)))
    if audience is not None:
        edit_yaml(root / "agent.yaml", lambda spec: spec.update(audience=audience))
    if file:
        # Generous limits unless a test asks for its own: most tests make many sessions from one address.
        body: dict[str, Any] = {"docs": docs, "openai": openai, "limits": {"session": 10_000, "messages": 10_000, "completions": 10_000}, **more}
        if widget:
            body["widget"] = widget
        (root / "deploy" / "dev.delivery.yaml").write_text(yaml.safe_dump(body, sort_keys=False), encoding="utf-8")
    return root


@asynccontextmanager
async def serving_delivery(settings: HostSettings, root: Path, *, replies: list[Any] | None = None,
                           model: httpx.AsyncBaseTransport | None = None, extra_secrets: dict[str, str] | None = None,
                           **create: Any) -> AsyncIterator[Api]:
    transport = model if model is not None else CensusTransport("anthropic", replies or [])
    secrets = key_secrets(**token_values(), **secret_values(), **(extra_secrets or {}))
    async with httpx.AsyncClient(transport=transport) as http, bootstrap(settings, secrets=secrets) as host:
        put_client_on_path(root)
        async with open_kernel(host, load_client(root, "dev"), http_client=http) as kernel:
            app = create_app(kernel, await authenticator_for(kernel), **create)
            async with contextlib.AsyncExitStack() as stack:
                mcp = getattr(app.state, "mcp", None)
                if mcp is not None:   # phase 2: what `serve` does in its loop exit stack
                    await stack.enter_async_context(mcp.run())
                client = await stack.enter_async_context(
                    httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://agentogami.test"))
                api = Api(client, kernel, host)
                api.app = app  # type: ignore[attr-defined]
                api.transport = transport  # type: ignore[attr-defined]
                yield api


async def viewer_attached(api: Api, run_id: str | None = None, *, timeout_s: float = 20.0) -> None:
    """Wait until a stream of a run has subscribed to its live text, which has no replay: attach the viewer first, then start the
    worker. `run_id` names the run; none means the one run of this client that a viewer has joined (the route that starts a run,
    like `/v1/chat/completions`, names no run before it answers). Polls `kernel.deltas.subscribers`, never a fixed pause."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        ids = [run_id] if run_id else [row["run_id"] for row in await fetch(
            api.host, "SELECT run_id FROM runs WHERE client_id = :c", c=api.kernel.host.settings.client_id)]
        if any(api.kernel.deltas.subscribers(one) for one in ids):
            return
        if loop.time() > deadline:
            raise AssertionError(f"no viewer subscribed to {run_id or 'a run of this client'} within {timeout_s} s")
        await asyncio.sleep(0.005)


@asynccontextmanager
async def working(kernel: Any) -> AsyncIterator[None]:
    """A worker: claim a run, execute it, until the block ends."""

    async def loop() -> None:
        while True:
            for lease in await kernel.runtime.claim(new_id("worker"), 1):
                await kernel.runtime.execute(lease)
            await asyncio.sleep(0.02)

    task = asyncio.create_task(loop())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
