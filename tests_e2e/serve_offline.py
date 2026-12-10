"""The one host (02.40) with a scripted model: the live Ring-2/Ring-3 backend (05.22).

It boots what `python -m agentogami.hosts` boots (`serve` with `kernel_factory`: the kernel, the scanner, the worker
and the API on `/api`), for the packaged brain client (`clients/brain`, the designer), on a fresh Postgres schema
of the test database and a fresh workspaces folder. The only difference from the product is the model seam: the
provider's HTTP client is the census transport (`agentogami.testing.census.models.CensusTransport`), which answers
every model request with a scripted reply and records it, and every other httpx transport refuses to send, so this
entry never reads `.env`, never holds a real key, and cannot go live even by accident.

The workspace/vault stores are the retained ones the host serves (`hosts/product.py:ProductServices`), the vault
on a dev sealer with a fixed test master key.

Env: PORT (required) · WORKSPACES_DIR (required, inside tests_e2e/artifacts, reset on every start) ·
AGENTOGAMI_TEST_DATABASE_URL (required: the test database, whose name ends in `_test`; a schema of its own is
created for the run and dropped at its stop; a SIGKILL leaves the schema behind, `pytest_*` named).

Two bearer tokens are served (the UI keeps one in `localStorage["agentogami_token"]`): `OWNER_TOKEN`, a client user,
and `OPS_TOKEN`, the same account's operator (it also opens the operator area).

Billing mode (spec B7; `AGENTOGAMI_E2E_BILLING=1`, test-only: this file is not part of the product): the host runs with the
production `clients/brain/billing.yaml` (a copy, its public URL `AGENTOGAMI_E2E_PUBLIC_URL`, the Studio's origin) and the billing
library's in-memory Stripe (`billingkit.testing.FakeStripe`) as its gateway, handed to `serve` through its `billing_factory` argument.
The factory is not reachable from `python -m agentogami.hosts` (no environment value or file selects it). More people are served:
`BILLING_TOKENS` (three client users on accounts of their own, and `BILLING_BOSS_TOKEN`, an operator of the deployment's own account,
the one the admin Billing area opens for). A small HTTP server on `AGENTOGAMI_E2E_HOOK_PORT` (127.0.0.1, a thread of this process)
plays the customer's side of Stripe for the browser journeys: `POST /_test/billing/complete-checkout` pays the newest open Checkout
session and delivers Stripe's webhooks, `POST /_test/billing/drain` spends an account's credits, `GET /_test/billing/status` reads one.
"""

from __future__ import annotations

import sys as _sys0549  # 05.49: the brain package is a separate distribution; from a checkout, find its src/
from pathlib import Path as _Path0549
_sys0549.path.insert(0, str(next(p for p in _Path0549(__file__).resolve().parents if (p / "clients" / "brain" / "src" / "brain").is_dir()) / "clients" / "brain" / "src"))
import asyncio
import json
import os
import shutil
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

import httpx
import yaml

from agentogami.adapters.secrets import EnvSecretResolver, variable_for
from agentogami.contracts import SecretRef
from agentogami.hosts.settings import HostSettings

OWNER_TOKEN = "akt-e2e-owner-6f1c0e9d2b7a4c58a1e3f0b9d7c6e5a4"
OPS_TOKEN = "akt-e2e-ops-e9d2b7a4c58a1e3f0b9d7c6e5a46f1c0"
CLIENT_ID = "e2e-offline"
REPLY = ("Noted your needs. When you are ready, tell me to design it and I will "
         "put the design together for you.")
# What the brain spec's `client` role grants (clients/brain/agent.yaml policy.roles). A spec's roles are a ceiling
#, so the copy of the spec made for this run gains an `operator` role: the client's scopes and the operator's.
CLIENT_SCOPES = ["tools.read", "workspace.propose", "workspace.build", "tasks.read", "tasks.write",
                 "tools.execute", "workspace.notes", "credentials.write"]
FAKE_KEY = "sk-fake-e2e-offline-key-0123456789abcdef"  # a literal fake, never a credential
# Billing mode: client users on accounts of their own (so one journey's balance never touches another's), and the deployment's operator.
BILLING_TOKENS = {
    "free": ("akt-e2e-bill-free-3a9c1e7b5d2f4086b1c3d5e7f9a1b3c5", "bill-free"),
    "pro": ("akt-e2e-bill-pro-7b5d2f4086b1c3d5e7f9a1b3c53a9c1e", "bill-pro"),
    "drain": ("akt-e2e-bill-drain-5d2f4086b1c3d5e7f9a1b3c53a9c1e7b", "bill-drain"),
}
BILLING_BOSS_TOKEN = "akt-e2e-bill-boss-2f4086b1c3d5e7f9a1b3c53a9c1e7b5d"
BILLING_ON = os.environ.get("AGENTOGAMI_E2E_BILLING") == "1"


def _fresh_artifact_dir(path: Path) -> Path:
    """Reset only a named child of the Ring-3 artifact directory."""
    allowed = (Path(__file__).resolve().parent / "artifacts").resolve()
    resolved = path.resolve()
    if resolved == allowed:
        raise RuntimeError("refusing to reset the E2E artifact root itself")
    try:
        resolved.relative_to(allowed)
    except ValueError as exc:
        raise RuntimeError(
            "WORKSPACES_DIR must be inside tests_e2e/artifacts"
        ) from exc
    if resolved.exists():
        shutil.rmtree(resolved)
    resolved.mkdir(parents=True)
    return resolved


def _client_copy(root: Path) -> Path:
    """The brain client copied beside the run, its deploy file given the two test tokens."""
    client = root / "client"
    shutil.copytree(REPO / "clients" / "brain", client, ignore=shutil.ignore_patterns("__pycache__"))
    from agentogami.kernel.runtime.inspection import OPERATOR_SCOPE
    spec_path = client / "agent.yaml"
    spec = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
    spec["policy"]["roles"]["operator"] = [*CLIENT_SCOPES, OPERATOR_SCOPE]
    spec_path.write_text(yaml.safe_dump(spec, sort_keys=False), encoding="utf-8")
    deploy_path = client / "deploy" / "dev.yaml"
    deploy = yaml.safe_load(deploy_path.read_text(encoding="utf-8"))
    tokens = [
        {"token": {"secret": "tokens/owner"}, "account": "t1", "user": "u1", "scopes": CLIENT_SCOPES,
         "roles": ["client"]},
        {"token": {"secret": "tokens/ops"}, "account": "t1", "user": "u9",
         "scopes": [*CLIENT_SCOPES, OPERATOR_SCOPE], "roles": ["operator"]},
    ]
    if BILLING_ON:   # People with accounts of their own, and the operator of the deployment's own account (the admin Billing area)
        tokens += [{"token": {"secret": f"tokens/{name}"}, "account": account, "user": "u1", "scopes": CLIENT_SCOPES,
                    "roles": ["client"]} for name, (_, account) in BILLING_TOKENS.items()]
        tokens.append({"token": {"secret": "tokens/billing-boss"}, "account": CLIENT_ID, "user": "boss",
                       "scopes": [*CLIENT_SCOPES, OPERATOR_SCOPE], "roles": ["operator"]})
    deploy["identity"] = {"tokens": tokens}
    deploy["budget"] = {"principal_day": {"amount": 5_000_000, "currency": "USD"}}
    deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding="utf-8")
    return client


def _secrets() -> EnvSecretResolver:
    billing = ({variable_for(SecretRef(secret=f"tokens/{name}")): token for name, (token, _) in BILLING_TOKENS.items()}
               | {variable_for(SecretRef(secret="tokens/billing-boss")): BILLING_BOSS_TOKEN}) if BILLING_ON else {}
    values = {variable_for(SecretRef(secret="tokens/owner")): OWNER_TOKEN,
              variable_for(SecretRef(secret="tokens/ops")): OPS_TOKEN,
              **billing,
              "AGENTOGAMI_SECRET_ANTHROPIC_API_KEY": FAKE_KEY,
              # gave the brain client's embedding route its own secret (`clients/brain/deploy/dev.yaml`), and
              # a host whose spec names a secret it cannot resolve refuses to start: without this the offline stack
              # never became healthy and every ring-2 and ring-3 test errored. Fake, like the gateway's above: the
              # scripted model answers and nothing here embeds.
              "AGENTOGAMI_SECRET_OPENAI_API_KEY": FAKE_KEY,
              "AGENTOGAMI_SECRET_OPENROUTER_API_KEY": FAKE_KEY,
              "AGENTOGAMI_SECRET_POSTGRES_DSN": "postgresql+psycopg://fake:fake@127.0.0.1:1/offline"}
    return EnvSecretResolver(values)


def _sandbox_config(root: Path) -> None:
    """The operator's explicit, pinned task-sandbox file. The brain profile requires an execution backend to start;
    this configuration is inert here: the scripted model never asks for generated code to run, and nothing is
    launched or discovered at start (`hosts/task_sandbox.py:configured_task_sandbox`)."""
    digest = "sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e"
    path = root / "task-sandbox.json"
    path.write_text(json.dumps({
        "image_digest": digest, "image": "python@" + digest, "staging_root": str(root),
        "limits": {"cpus": 1.0, "memory_bytes": 64 * 1024 * 1024, "max_processes": 24, "wall_time_s": 20.0,
                   "output_bytes": 4096},
        "scratch_quota_bytes": 5 * 1024 * 1024, "manifest_limit_bytes": 65536, "sandbox_python": "python"}),
        encoding="utf-8")
    os.environ["AGENTOGAMI_TASK_SANDBOX_CONFIG"] = str(path)


def _refuse_real_network() -> None:
    """A real async HTTP transport refuses to send: only the census transport answers a model request."""
    async def refuse(self, request):
        raise AssertionError(f"a real HTTP request was attempted: {request.method} {request.url.host}")
    httpx.AsyncHTTPTransport.handle_async_request = refuse  # type: ignore[method-assign]


def _home_brief(sent):
    """Studio redesign slice 7: at Home a new agent starts from the brain's start_build card, so a Home request that offers
    `offer_actions` and is not answering a tool result is answered with one card whose brief is what the person wrote. None for
    every other request (a design conversation is never offered the tool)."""
    try:
        body = json.loads(sent.body)
    except (AttributeError, TypeError, ValueError):
        return None
    if "offer_actions" not in {tool.get("name") for tool in body.get("tools", []) if isinstance(tool, dict)}:
        return None
    last = (body.get("messages") or [{}])[-1]
    content = last.get("content")
    blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content if isinstance(content, list) else []
    if last.get("role") != "user" or any(isinstance(block, dict) and block.get("type") == "tool_result" for block in blocks):
        return None
    texts = [block.get("text", "") for block in blocks if isinstance(block, dict) and block.get("type") == "text"]
    brief = " ".join((texts[0] if texts else "").split())[:2000]
    return brief or None


async def _scripted_reply(sent):
    from agentogami.testing.census.models import Text, ToolCall
    brief = _home_brief(sent)
    if brief:
        return ToolCall("offer_actions", {"cards": [{"kind": "start_build", "label": "Build this agent", "brief": brief}]})
    return Text(REPLY)


class _BillingHooks:
    """Billing mode's customer side of Stripe (the module docstring): the billing object and its in-memory Stripe, built by `factory`
    on the host's loop, and the small HTTP server (a thread) the browser journeys call. Every call into the library runs on the host's
    loop (`run_coroutine_threadsafe`): the fake and the service are never touched from the server's thread."""

    WEBHOOK_SECRET = "whsec_e2e_offline_fake"

    def __init__(self, data_root: Path) -> None:
        self.data_root = data_root
        self.loop: asyncio.AbstractEventLoop | None = None
        self.billing = None
        self.fake = None

    def config(self) -> Path:
        """A copy of the production billing.yaml beside the run; the Studio's origin is the public URL (checkout's return address)."""
        os.environ["AGENTOGAMI_PUBLIC_URL"] = os.environ["AGENTOGAMI_E2E_PUBLIC_URL"]
        path = self.data_root / "billing.yaml"
        shutil.copyfile(REPO / "clients" / "brain" / "billing.yaml", path)
        os.environ["AGENTOGAMI_BILLING_CONFIG"] = str(path)
        return path

    def factory(self, kernel):
        """`serve(billing_factory=...)`: the platform's billing on billingkit's FakeStripe (no network), its catalog synced. Built by
        the billing provider `serve` itself would use (`__main__.platform_billing`), so the journeys run against an installed plugin."""
        import datetime as dt
        from billingkit.testing import AsyncFakeStripe, FakeClock, FakeStripe
        from agentogami.hosts.services import billing_provider
        billing_for = billing_provider()   # an installed billing plugin's, as `serve` would choose; else the built-in module's
        if billing_for is None:
            from agentogami.hosts.billing import billing_for
        clock = FakeClock(dt.datetime.now(dt.timezone.utc))
        self.fake = FakeStripe(clock, webhook_secret=self.WEBHOOK_SECRET)
        self.billing = billing_for(kernel, gateway=AsyncFakeStripe(self.fake), clock=clock.now)
        self.fake.sync_catalog(self.billing.service.config)
        self.loop = asyncio.get_running_loop()
        return self.billing

    async def complete_checkout(self, session_id: str | None) -> dict:
        """The customer pays the newest open Checkout session (or `session_id`), and Stripe's webhooks reach the service."""
        sessions = [s for s in self.fake.sessions.values() if s["status"] == "open"]
        if session_id is None:
            if not sessions:
                raise LookupError("no open checkout session")
            session_id = sessions[-1]["id"]
        done = self.fake.complete_checkout(session_id)
        delivered = await self.fake.deliver_async(self.billing.service)
        return {"session_id": session_id, "status": done["status"], "events": len(delivered)}

    async def drain(self, tenant: str) -> dict:
        """Spend everything the account has, as run charges would (the balance never goes below zero)."""
        await self.billing.service.consume(f"acct:{tenant}", 10**9, allow_partial=True)
        return await self.status(tenant)

    async def status(self, tenant: str) -> dict:
        status = await self.billing.service.get_status(f"acct:{tenant}")
        return {"plan": None if status.plan is None else status.plan.key, "available": status.available, "credits": status.credits}

    def serve(self, port: int) -> None:
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from urllib.parse import parse_qs, urlsplit
        hooks = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:   # the run's log holds no request lines
                return

            def reply(self, status: int, body: dict) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def handle_hook(self, method: str) -> None:
                url = urlsplit(self.path)
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}") if length else {}
                if hooks.loop is None:
                    return self.reply(503, {"error": "billing is not up yet"})
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                try:
                    if (method, url.path) == ("POST", "/_test/billing/complete-checkout"):
                        work = hooks.complete_checkout(body.get("session_id"))
                    elif (method, url.path) == ("POST", "/_test/billing/drain"):
                        work = hooks.drain(str(body["tenant"]))
                    elif (method, url.path) == ("GET", "/_test/billing/status"):
                        work = hooks.status(query["tenant"])
                    else:
                        return self.reply(404, {"error": "no such hook"})
                    self.reply(200, asyncio.run_coroutine_threadsafe(work, hooks.loop).result(timeout=30))
                except Exception as error:  # noqa: BLE001 - a test hook says what went wrong
                    self.reply(500, {"error": f"{type(error).__name__}: {error}"})

            def do_GET(self) -> None:
                self.handle_hook("GET")

            def do_POST(self) -> None:
                self.handle_hook("POST")

        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        threading.Thread(target=server.serve_forever, name="e2e-billing-hooks", daemon=True).start()


async def _run(port: int, workspace_root: Path, data_root: Path, schema) -> None:
    from brain.ext.vault import DevSealer, Vault, audit_to_store
    from brain.ext.workspace import WorkspaceStore
    from agentogami.hosts.__main__ import serve
    from agentogami.hosts.brain import host_brain_deps
    from agentogami.hosts.client import check_environment, load_client, put_client_on_path
    from agentogami.hosts.product import ProductServices
    from agentogami.hosts.task_sandbox import configured_task_sandbox
    from agentogami.hosts.wiring import kernel_factory
    from agentogami.kernel.state.migrate import upgrade
    from agentogami.testing.census.models import CensusTransport

    engine = schema.engine()
    try:
        await upgrade(engine, contract=True)
    finally:
        await engine.dispose()

    _sandbox_config(data_root)
    settings = HostSettings(
        database_url=schema.url.render_as_string(hide_password=False), client_id=CLIENT_ID,
        artifacts_dir=data_root / "blobs", client_root=_client_copy(data_root), port=port,
        drain_s=2.0)  # a stop in the test harness does not wait out a run
    client = load_client(settings.client_root, "dev")
    check_environment(client)
    put_client_on_path(client.root)
    secrets = _secrets()
    # The vault lives BESIDE the workspaces dir, never inside it; a DevSealer with a fixed test master key keeps
    # the run deterministic and dependency-free.
    store = WorkspaceStore(workspace_root)
    vault = Vault(data_root / "vault.sqlite", DevSealer("e2e-offline-master-key"),
                  workspaces_root=store.root, audit=audit_to_store(store))
    products = ProductServices(workspace_root, workspaces=store, vault=vault)
    # One scripted reply per model request; a long list, never an endless one.
    hooks = _BillingHooks(data_root) if BILLING_ON else None
    if hooks is not None:
        hooks.config()
        hooks.serve(int(os.environ["AGENTOGAMI_E2E_HOOK_PORT"]))
    transport = CensusTransport("anthropic", [_scripted_reply] * 100_000)
    async with httpx.AsyncClient(transport=transport) as http:
        deps = await host_brain_deps(settings, client, secrets, products=products)
        factory = kernel_factory(client, http_client=http, client_deps=deps, products=products,
                                 _task_sandbox=configured_task_sandbox())
        print(f"E2E offline platform ready on 127.0.0.1:{port}", flush=True)
        await serve(settings, asyncio.Event(), secrets=secrets, database_ref=client.deploy.state.postgres_dsn,
                    kernel=factory, products=products, billing_factory=None if hooks is None else hooks.factory)


def main() -> None:
    from agentogami.hosts.loop import run_host
    from agentogami.testing.db import isolated_schema, read_test_database_url
    port = int(os.environ["PORT"])
    url = read_test_database_url()
    if url is None:
        raise SystemExit("serve_offline needs AGENTOGAMI_TEST_DATABASE_URL (a Postgres database whose name ends in _test)")
    workspace_root = _fresh_artifact_dir(Path(os.environ["WORKSPACES_DIR"]))
    data_root = _fresh_artifact_dir(workspace_root.parent / f"{workspace_root.name}-platform-data")
    _refuse_real_network()
    with isolated_schema(url) as schema:
        run_host(_run(port, workspace_root, data_root, schema))


if __name__ == "__main__":
    main()
