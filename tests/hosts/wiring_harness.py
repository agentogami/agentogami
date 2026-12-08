"""The wiring tests' harness (T02.42 part 1; `tests/hosts/test_wiring.py`): a real client folder, the host's
settings on a migrated schema, a resolver over fake keys, and the reads the tests make of the database.

- `copy_client(tmp_path)`: `examples/assist_minimal` copied into the test's folder, with `edit_yaml` to change
  its `agent.yaml` or `deploy/dev.yaml`, and `with_extra_tools` to add the module `wiring_extra_tools`: `text.big`
  (a READ of scope `text.read` whose result is about 12,000 tokens, over a tool's 10,000) and `notes.read` (a
  READ of scope `notes.read`).
- `restored_imports()`: the host puts the client's folder first on `sys.path` for good, and compose imports
  its tool modules (`tools`, `wiring_extra_tools`) by name; the block puts `sys.path` and those modules back, so
  the next test imports its own copy.
- `key_secrets()`: the host's `EnvSecretResolver` over a test mapping holding only the example's fake provider
  key, never the process environment.
- `settings_for(schema, tmp_path, root)`: `HostSettings` on the schema, a client id of the test's own (so the
  claims and the relay meet no other test's runs) and the copy as the client's root; `app` tags the host's
  connections so `open_connections` can count them at the server.

Every async step runs through `run_async` on its own loop (rule 5). The module has its own name, so the
tests import it directly (a test never imports `conftest`).
"""

from __future__ import annotations

import asyncio
import shutil
import sys
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import uuid4

import yaml
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from agentogami.adapters.secrets import EnvSecretResolver, variable_for
from agentogami.contracts import Principal, PrincipalKind, SecretRef
from agentogami.hosts.settings import HostSettings
from agentogami.testing.db import PgSchema

REPO = Path(__file__).resolve().parents[2]
EXAMPLE = REPO / "examples" / "assist_minimal"
FAKE_KEY = "sk-fake-wiring-key-0123456789abcdef"  # a literal fake, never a real credential
KEY_VARIABLE = variable_for(SecretRef(secret="assist-minimal/dev/anthropic"))
DSN_VARIABLE = variable_for(SecretRef(secret="assist-minimal/dev/postgres-dsn"))
EXTRA_MODULE = "wiring_extra_tools"
CLIENT_MODULES = ("tools", EXTRA_MODULE)
TENANT = "t1"

# The extra tools, as a client writes them (examples/assist_minimal/tools.py is the shape).
EXTRA_TOOLS = '''"""Extra READ tools of the wiring tests (tests/hosts/wiring_harness.py)."""

from pydantic import BaseModel

from agentogami.api import NEVER, AuthorizedAction, EffectClass, ToolContext, ToolOutcome, ToolSpec, tool

BIG = "row of filler text for the wiring spill test\\n" * 1100  # 49,500 characters: about 12,000 tokens


class NoArgs(BaseModel):
    pass


@tool(ToolSpec(
    name="text.big", version="1", input_model=NoArgs, effect=EffectClass.READ, scopes=frozenset({"text.read"}),
    approval=NEVER,
))
async def big(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    return ToolOutcome.success(receipt=None, model_result=BIG)


@tool(ToolSpec(
    name="notes.read", version="1", input_model=NoArgs, effect=EffectClass.READ, scopes=frozenset({"notes.read"}),
    approval=NEVER,
))
async def notes(action: AuthorizedAction, ctx: ToolContext) -> ToolOutcome:
    return ToolOutcome.success(receipt=None, model_result="no notes")
'''


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex[:12]}"


def copy_client(tmp_path: Path) -> Path:
    """A copy of `examples/assist_minimal` under `tmp_path`, without its bytecode."""
    root = tmp_path / "client"
    shutil.copytree(EXAMPLE, root, ignore=shutil.ignore_patterns("__pycache__"))
    return root


def edit_yaml(path: Path, change: Callable[[dict[str, Any]], None]) -> None:
    """Load `path`, let `change` edit the mapping in place, and write it back."""
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")


def with_extra_tools(root: Path) -> None:
    """Add `wiring_extra_tools` (see the module docstring) to the client at `root`."""
    (root / f"{EXTRA_MODULE}.py").write_text(EXTRA_TOOLS, encoding="utf-8")
    edit_yaml(root / "agent.yaml", lambda spec: spec["tools"].update(modules=["tools", EXTRA_MODULE]))


@contextmanager
def restored_imports() -> Iterator[None]:
    """`sys.path` and the client's tool modules as they were before the block (see the module docstring)."""
    path = list(sys.path)
    before = {name: sys.modules.pop(name) for name in CLIENT_MODULES if name in sys.modules}
    try:
        yield
    finally:
        sys.path[:] = path
        for name in CLIENT_MODULES:
            sys.modules.pop(name, None)
        sys.modules.update(before)


def key_secrets(**more: str) -> EnvSecretResolver:
    """The host's resolver over a test mapping: the example's fake provider key, and `more`."""
    return EnvSecretResolver({KEY_VARIABLE: FAKE_KEY, **more})


def principal(client_id: str, *scopes: str, subject_id: str = "u1") -> Principal:
    return Principal(
        client_id=client_id, tenant_id=TENANT, subject_id=subject_id, kind=PrincipalKind.USER,
        scopes=frozenset(scopes or ("text.read",)),
    )


def app_name() -> str:
    """A name only this test's connections carry, so the server can be asked how many are still open."""
    return f"agentogami-wiring-{uuid4().hex}"


def database_url(schema: PgSchema, app: str | None = None) -> str:
    url = schema.url if app is None else schema.url.update_query_dict({"application_name": app})
    return url.render_as_string(hide_password=False)


def settings_for(schema: PgSchema, tmp_path: Path, root: Path, *, app: str | None = None, **fields: Any) -> HostSettings:
    """The host's settings on `schema`, with a client of the test's own and the client at `root`. Its API listens on
    a port the OS picks (`port=0`) unless `fields` says otherwise: `serve` with a kernel binds one (02.42)."""
    return HostSettings(
        database_url=database_url(schema, app),
        client_id=new_id("client"),
        artifacts_dir=tmp_path / "blobs",
        client_root=root,
        **{"port": 0, **fields},
    )


def open_connections(schema: PgSchema, app: str) -> int:
    """How many connections the server holds that were opened as `app`."""
    admin = create_engine(schema.url, poolclass=NullPool)
    try:
        with admin.connect() as connection:
            query = text("SELECT count(*) FROM pg_stat_activity WHERE application_name = :app")
            return int(connection.execute(query, {"app": app}).scalar_one())
    finally:
        admin.dispose()


def wait_until(condition: Callable[[], bool], what: str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.05)


async def eventually(condition: Callable[[], Awaitable[bool]], what: str, timeout: float = 15.0) -> None:
    """Await `condition()` until it is true, on the running loop (the relay runs on it too)."""
    deadline = time.monotonic() + timeout
    while not await condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.1)
