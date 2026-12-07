"""Private B9 hard-killed worker; production bootstrap, wiring and runtime."""
from datetime import datetime
import json
import os
from pathlib import Path
import socket

import httpx

from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import load_client
from agentogami.hosts.settings import HostSettings
from agentogami.hosts.wiring import open_kernel
from agentogami.adapters.secrets import EnvSecretResolver
from agentogami.testing.conformance._approved_reads_fixture import ObservedRouter, destination, fixture_client
from agentogami.testing.db import run_async
from agentogami.testing.reference.harness import BARRIER_VAR, CLOCK_VAR, SCRIPTS_VAR, HarnessClock


async def run():
    settings = HostSettings.from_env()
    clock = HarnessClock(datetime.fromisoformat(os.environ[CLOCK_VAR]))
    client = fixture_client(load_client(settings.client_root, settings.env))
    scripts = json.loads(os.environ[SCRIPTS_VAR])
    async with bootstrap(settings, secrets=EnvSecretResolver(os.environ)) as host:
        router = ObservedRouter(host.engine, scripts, {}, Path(os.environ["AGENTOGAMI_B9_PROVIDER"]))
        async with httpx.AsyncClient(transport=router) as http:
            with destination(host.engine, Path(os.environ["AGENTOGAMI_B9_BODY"]), Path(os.environ[BARRIER_VAR])):
                async with open_kernel(host, client, http_client=http, clock=clock) as kernel:
                    [lease] = await kernel.runtime.claim("b9-killed-worker", 1)
                    await kernel.runtime.execute(lease)
    raise AssertionError("B9 read body returned without the live hard kill")


def main():
    # The subprocess does not inherit pytest's socket patch. Keep the same
    # loopback-only guard; the fake model is an in-process HTTP transport.
    connect = socket.socket.connect
    def guarded_connect(sock, address):
        if not (isinstance(address, tuple) and address[0] in {"127.0.0.1", "localhost", "::1"}):
            raise AssertionError("B9 child attempted external network")
        return connect(sock, address)
    socket.socket.connect = guarded_connect
    run_async(run())
