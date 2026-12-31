"""The live check of a ready connection, run by hand by the person who adds or reviews it (docs/ADDING-A-CONNECTION.md).

    python scripts/check_connection_entry.py agentogami/data/connections/<slug>.yaml

It runs the offline checks, signs in to the vendor's server with your own test account, lists the server's tools, calls
the entry's probe, and prints the `reviewed_digest` to paste into the entry. It is a script and not a test because it
reaches the vendor's server; the test suite stays offline.

- `auth.type: key`: the key is read from the environment variable CONNECTION_KEY. It is never an argument and never printed.
- `auth.type: client_credentials`: the two values are read from CONNECTION_CLIENT_ID and CONNECTION_CLIENT_SECRET, the same way.
- `auth.type: oauth`: the platform's own sign-in code (`hosts/mcp_oauth.begin` and `finish`, with dynamic client registration)
  runs against the server; your browser opens the server's sign-in page and comes back to a one-time address on this machine
  (127.0.0.1, a port the system picks). The token stays in this process's memory and is never written or printed.

An mcp entry's server is listed and its probe called. An http entry with `tools.requests` has nothing to list: the check calls its
probe, by the code that runs a connector's tools, and prints what each tool sends. Nothing else is called. Every connection is the
platform's guarded one: https, public addresses only, no redirect. An entry with a part of its address left open
(`https://{shop}.vendor.example`) takes your test account's part with `--address`.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import secrets
import sys
import time
import webbrowser
from collections.abc import Iterable, Mapping
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import yaml

from agentogami import connections

KEY_VARIABLE = "CONNECTION_KEY"
VALUE_VARIABLES = {"client_id": "CONNECTION_CLIENT_ID", "client_secret": "CONNECTION_CLIENT_SECRET"}   # for client_credentials
SIGN_IN_WAIT_S = 300      # how long the script waits for you to finish signing in, in seconds
NOT_REVIEWED = "sha256:" + "0" * 64      # stands in, in memory only, for the digest an entry does not have yet; matches no tools


# ---- pure parts (tested offline: tests/connections/test_check_connection_entry.py) --------------------------------------------

def load(path: Path) -> connections.Entry:
    """The entry in `path` after the offline checks; ValueError naming each problem. The one thing it may still lack is the
    `reviewed_digest` of an mcp entry, which this script is there to print: the report then says so and does not pass."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    tools = raw.get("tools") if isinstance(raw, dict) else None
    if isinstance(tools, dict) and raw.get("kind") == "mcp" and tools.get("reviewed_digest") is None:
        raw = {**raw, "tools": {**tools, "reviewed_digest": NOT_REVIEWED}}
    found = connections.problems(raw, slug=path.stem)
    if found:
        raise ValueError(f"{path.name}: " + "; ".join(found))
    return connections.Entry.model_validate(raw)


def served(tools: Iterable) -> tuple[dict[str, str], dict[str, bool]]:
    """({name: served pin}, {name: the server's own read-only mark}) of the tools a server listed (`mcp.types.Tool` objects)."""
    pins, hints = {}, {}
    for tool in tools:
        pins[tool.name] = connections.served_pin(tool.name, tool.description, tool.inputSchema)
        annotations = getattr(tool, "annotations", None)
        hints[tool.name] = annotations is not None and getattr(annotations, "readOnlyHint", None) is True
    return pins, hints


def report(entry: connections.Entry, pins: Mapping[str, str], hints: Mapping[str, bool], probe_error: str | None
           ) -> tuple[list[str], bool]:
    """The lines to print and whether the entry passed: every listed tool is served, the probe answered, and the digest
    of the read tools is the entry's."""
    lines, ok = [], True
    listed = set(entry.tools.read) | set(entry.tools.write)
    lines.append(f"The server lists {len(pins)} tool(s):")
    for name in sorted(pins):
        kind = "read" if name in entry.tools.read else "write" if name in entry.tools.write else "not in the entry (a write)"
        mark = "read-only by the server" if hints.get(name) else "no read-only mark"
        lines.append(f"  {name:40} {kind:28} {mark}")
    missing = sorted(listed - set(pins))
    if missing:
        ok = False
        lines.append(f"FAIL: the entry lists tools the server does not serve: {', '.join(missing)}")
    digest = connections.reviewed_digest(pins, entry.tools.read)
    if probe_error is not None:
        ok = False
        lines.append(f"FAIL: the probe {entry.probe} did not answer: {probe_error}")
    else:
        lines.append(f"OK: the probe {entry.probe} answered.")
    if digest is None:
        ok = False
    elif digest == entry.tools.reviewed_digest:
        lines.append(f"OK: reviewed_digest matches: {digest}")
    else:
        ok = False
        lines.append("The read tools as served now hash to the digest below. If you reviewed them (each one only reads), "
                     "paste it into the entry as tools.reviewed_digest and run the check again:")
        lines.append(f"  reviewed_digest: {digest}")
    return lines, ok


def callback_answer(request_line: str, state: str) -> tuple[str, str | None]:
    """(code, iss) of the sign-in's return to this machine, from the first line of its HTTP request; ValueError when it is not
    the answer to this sign-in (another state, an error, no code)."""
    parts = request_line.split(" ")
    if len(parts) < 2 or parts[0] != "GET":
        raise ValueError("not a sign-in answer")
    query = parse_qs(urlsplit(parts[1]).query)
    if query.get("error"):
        raise ValueError(f"the server refused the sign-in: {query['error'][0][:100]}")
    if not secrets.compare_digest(query.get("state", [""])[0], state):
        raise ValueError("the answer belongs to another sign-in")
    code = query.get("code", [""])[0]
    if not code:
        raise ValueError("the answer carries no code")
    return code, query.get("iss", [None])[0]


def http_report(entry: connections.Entry, probe_error: str | None) -> tuple[list[str], bool]:
    """The lines for a web API: what each tool sends and how it runs, and whether the probe answered (its answer is never shown)."""
    lines = [f"The entry has {len(entry.tools.requests)} tool(s) at {entry.reach.url}:"]
    for name in [*entry.tools.read, *entry.tools.write]:
        request = entry.tools.requests[name]
        runs = "read" if name in entry.tools.read else "write, asks first"
        lines.append(f"  {name:32} {runs:18} {request.method:6} {request.path}")
    lines.append(f"OK: the probe {entry.probe} answered." if probe_error is None else
                 f"FAIL: the probe {entry.probe} did not answer: {probe_error}")
    return lines, probe_error is None


# ---- live parts ------------------------------------------------------------------------------------------------------------

async def _sign_in(entry: connections.Entry) -> str:
    """The access token of a sign-in with the platform's own code; kept in memory only."""
    from agentogami.adapters.http.mcp_guard import mcp_client_factory
    from agentogami.hosts import mcp_oauth
    answered: asyncio.Future = asyncio.get_running_loop().create_future()

    async def on_return(reader, writer):
        line = (await reader.readline()).decode("latin-1").strip()
        if not answered.done():
            answered.set_result(line)
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nConnection: close\r\n\r\n"
                     b"Signed in. You can close this tab and go back to the terminal.\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(on_return, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    redirect_uri = f"http://127.0.0.1:{port}/callback"
    scope = " ".join(entry.scopes.read) or None
    try:
        async with mcp_client_factory(limit=mcp_oauth.RESPONSE_LIMIT)() as client:
            address, pending, state = await mcp_oauth.begin(url=entry.reach.url, scope=scope, redirect_uri=redirect_uri,
                                                            client=client)
            print("Opening your browser to sign in. If it does not open, visit this address:\n  " + address)
            webbrowser.open(address)
            line = await asyncio.wait_for(answered, SIGN_IN_WAIT_S)
            code, issuer = callback_answer(line, state)
            grant = await mcp_oauth.finish(pending=pending, code=code, issuer_param=issuer, client=client, now=time.time())
            return grant["access"]
    finally:
        server.close()


async def _list_and_probe(entry: connections.Entry, headers: dict[str, str]):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    from agentogami.adapters.http.mcp_guard import mcp_client_factory
    async with streamablehttp_client(entry.reach.url, headers=headers, httpx_client_factory=mcp_client_factory()) as (
            read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools, cursor = [], None
            for _ in range(20):        # at most 20 pages
                page = await session.list_tools(cursor=cursor) if cursor else await session.list_tools()
                tools.extend(page.tools)
                cursor = page.nextCursor
                if not cursor:
                    break
            probe_error = None
            try:
                result = await session.call_tool(entry.probe, {})
                if result.isError:
                    probe_error = "the server answered with an error"
            except Exception as error:   # noqa: BLE001 - a script: say what kind of failure, never the text (it may quote a key)
                probe_error = type(error).__name__
            return tools, probe_error


def _web_client():
    from agentogami.adapters.http.web import create_web_client
    return create_web_client()


async def _probe_http(entry: connections.Entry, values: Mapping[str, str]) -> str | None:
    """The probe of a web API with your key, as the card's Test sends it: None, or the kind of its failure (never the answer).
    `values`: the key under "", or the client ID and the client secret under the names their refs end with."""
    from agentogami.adapters.http import recipe
    from agentogami.contracts import Secret
    plan = connections.connector(entry)
    declaration = recipe.declaration_of(plan["draft"], name=entry.slug, probe=plan["probe"], auth=plan["auth"],
                                        owner=dict.fromkeys(("client_id", "tenant_id", "subject_id"), "check"))

    async def secret(ref):
        return Secret(next(value for end, value in values.items() if ref.secret.endswith(end)))
    async with _web_client() as client:
        return (await recipe.probe(recipe.decode(declaration), client=client, secret=secret, env="live-check"))["error"]


async def _check(path: Path, address: str | None = None) -> int:
    entry = load(path)     # the offline checks first; a problem stops here
    if entry.reach.asks is not None and address is None:
        print(f"{path.name}: give your test account's part of {entry.reach.url} with --address: {entry.reach.asks}")
        return 1
    entry = connections.filled(entry, address)
    if entry.kind != "mcp" and not entry.tools.requests:
        print(f"{path.name}: the live check runs on kind mcp and on kind http with tools.requests; this entry is kind {entry.kind} "
              "without requests.")
        return 1
    if entry.auth.type == "oauth_registered":
        print(f"{path.name}: sign-in with a registered app is not available yet, so it cannot be checked live.")
        return 1
    if entry.auth.type == "key":
        key = os.environ.get(KEY_VARIABLE)
        if not key:
            print(f"Set the environment variable {KEY_VARIABLE} to your test account's key, then run the check again.")
            return 1
        if entry.kind == "http":
            lines, ok = http_report(entry, await _probe_http(entry, {"": key}))
            return _finish(lines, ok)
        headers = {entry.auth.header: key} if entry.auth.header else {"Authorization": f"Bearer {key}"}
    elif entry.auth.type == "client_credentials":
        values = {end: os.environ.get(variable) or "" for end, variable in VALUE_VARIABLES.items()}
        if not all(values.values()):
            print(f"Set the environment variables {' and '.join(VALUE_VARIABLES.values())} to your test account's values, then run the "
                  "check again.")
            return 1
        return _finish(*http_report(entry, await _probe_http(entry, values)))
    else:
        headers = {"Authorization": f"Bearer {await _sign_in(entry)}"}
    tools, probe_error = await _list_and_probe(entry, headers)
    pins, hints = served(tools)
    return _finish(*report(entry, pins, hints, probe_error))


def _finish(lines: list[str], ok: bool) -> int:
    print("\n".join(lines))
    print("PASSED: paste this output into your pull request." if ok else "NOT PASSED: see above.")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="The live check of one ready connection entry.")
    parser.add_argument("entry", type=Path, help="the entry file, agentogami/data/connections/<slug>.yaml")
    parser.add_argument("--address", help="your test account's own part of the address, for an entry whose reach.url has {name} in it")
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_check(args.entry, args.address))
    except ValueError as error:
        print(f"NOT PASSED: {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
