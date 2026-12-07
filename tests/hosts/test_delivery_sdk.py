"""T05.53c, the SDK half: the TypeScript SDK is generated from the delivery surface's OpenAPI document (work item 05.53;
scripts/gen_ts_sdk.py; opencode `generate.ts` is the pattern).

- `test_openapi_docs_and_sdk_generated` (in `test_delivery_docs.py`) holds the schema half.
- `test_sdk_is_what_the_hosts_schema_generates`: the real app's schema equals the committed `sdk/typescript/openapi.json`,
  and the committed SDK is what the generator makes from it. A route that changes without the SDK fails here (the fix:
  `AGENTOGAMI_WRITE_SDK=1 pytest tests/hosts/test_delivery_sdk.py`, which rewrites both).
- `test_sdk_compiles_and_talks_to_the_host_shape`: `tsc --strict` accepts the generated sources, and Node runs the SDK
  against a recording fetch (paths, bearer header, bodies, streams, errors, and the chat calls' `session` and
  `idempotencyKey` options as the `X-Agentogami-Session` and `Idempotency-Key` headers).
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from delivery_harness import delivery_client, serving_delivery
from test_api import api_db, no_network, on_the_host  # noqa: F401
from wiring_harness import settings_for

import agentogami
from agentogami.hosts.delivery_schema import delivery_openapi
from agentogami.testing.db import PgSchema

postgres = pytest.mark.postgres
ROOT = Path(agentogami.__file__).resolve().parent.parent
SDK = ROOT / "sdk" / "typescript"
TSC = ROOT / "ui" / "node_modules" / "typescript" / "bin" / "tsc"


def generator():
    spec = importlib.util.spec_from_file_location("gen_ts_sdk", ROOT / "scripts" / "gen_ts_sdk.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def live_schema(api_db: PgSchema, tmp_path: Path) -> dict:
    root = delivery_client(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> dict:
        async with serving_delivery(settings, root) as api:
            served = (await api.client.get("/api/openapi.json")).json()
            assert served == delivery_openapi(api.app, api.kernel)
            return served

    return on_the_host(root, scenario())


@postgres
def test_sdk_is_what_the_hosts_schema_generates(api_db: PgSchema, tmp_path: Path) -> None:
    schema = live_schema(api_db, tmp_path)
    gen = generator()
    files = gen.render_all(schema, agentogami.__version__)
    if os.environ.get("AGENTOGAMI_WRITE_SDK") == "1":
        gen.write(files, SDK)
    old = gen.stale(files, SDK)
    assert not old, f"sdk/typescript is out of date ({', '.join(old)}): run AGENTOGAMI_WRITE_SDK=1 pytest tests/hosts/test_delivery_sdk.py"
    # The files carry every operation of the schema and nothing else.
    client = files["src/client.ts"]
    names = {operation["operationId"] for methods in schema["paths"].values() for operation in methods.values()}
    for name in names:
        assert f" {name}(" in client or f" *{name}(" in client, name
    assert "streamChatCompletion" in client and "createChatCompletion" in client
    assert "/widget/v1/session" in client and "/v1/chat/completions" in client


def test_sdk_files_are_complete_and_check_mode_agrees() -> None:
    """The committed SDK regenerates from the committed document (the `--check` of the script, no app needed)."""
    gen = generator()
    assert gen.main(["--check"]) == 0
    for name in ("openapi.json", "package.json", "tsconfig.json", "README.md", "src/types.ts", "src/client.ts",
                 "src/runtime.ts", "src/index.ts", "test/client.test.ts"):
        assert (SDK / name).is_file(), name


@pytest.mark.skipif(shutil.which("node") is None or not TSC.is_file(), reason="needs node and ui/node_modules")
def test_sdk_compiles_and_talks_to_the_host_shape() -> None:
    compiled = subprocess.run(["node", str(TSC), "--noEmit", "-p", str(SDK / "tsconfig.json")], cwd=SDK,
                              capture_output=True, text=True, timeout=120)
    assert compiled.returncode == 0, compiled.stdout + compiled.stderr
    ran = subprocess.run(["node", "--experimental-strip-types", "--test", "test/client.test.ts"], cwd=SDK, capture_output=True, text=True, timeout=120)
    assert ran.returncode == 0, ran.stdout + ran.stderr
    assert "ℹ pass 8" in ran.stdout and "ℹ fail 0" in ran.stdout


def test_sdk_does_not_trust_the_schema_with_the_operator_surface() -> None:
    """The delivered schema holds none of the studio, admin or operator routes, so the SDK has no method for them."""
    schema = json.loads((SDK / "openapi.json").read_text())
    assert not [path for path in schema["paths"] if path.startswith(("/api/workspaces", "/api/admin", "/api/credentials"))]
    client = (SDK / "src" / "client.ts").read_text()
    for forbidden in ("/api/workspaces", "/api/admin", "/inspect", "/api/credentials", "/api/policy"):
        assert forbidden not in client, forbidden


def test_script_reads_the_document_from_a_running_host(tmp_path: Path) -> None:
    """`--url` generates the same files from a host's `/api/openapi.json` (here a loopback server of the committed one)."""
    import http.server
    import threading

    body = (SDK / "openapi.json").read_bytes()

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        gen = generator()
        assert gen.main(["--url", f"http://127.0.0.1:{server.server_port}/api/openapi.json", "--out", str(tmp_path)]) == 0
    finally:
        server.shutdown()
    assert generator().stale(generator().render_all(json.loads(body), agentogami.__version__), tmp_path) == []
