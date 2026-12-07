"""The UNCONFINED local runner of a custom tool's code, for tests of the tool's semantics only (its answer, redaction,
timeouts, the uncertain outcome of a write). It runs the code as a plain child of the test process, which is exactly what
production must never do (security review 1: the child can read the parent's environment and files and reach the network), so
it lives in the test kit and a test opts in by name:

    from agentogami.testing.custom_tools_local import allow_unconfined
    allow_unconfined(monkeypatch)
"""
from __future__ import annotations

import asyncio

from agentogami.hosts import custom_tools as host


class LocalProcessRunner:
    """`run(tools, payload, stop=...)` -> (exit code, stdout, stderr, flooded, timed out), as the host's runner port takes it."""

    async def run(self, tools, payload: bytes, *, stop, tenant=None):
        # `-I` ignores PYTHONUTF8 and PYTHONIOENCODING, so UTF-8 mode is asked for on the command line
        return await asyncio.to_thread(host._run, (tools.python, '-I', '-X', 'utf8', '-c', host._DRIVER), payload,
                                       timeout_s=tools.timeout_s, max_bytes=tools.max_bytes, stop=stop)


def allow_unconfined(monkeypatch) -> None:
    """Every CustomTools this test builds runs its tools as local children (never in production), also where the host would
    pick a confined runner (`hosts/custom_tool_sandbox.runner_for`)."""
    from agentogami.hosts import custom_tool_sandbox
    local = LocalProcessRunner()
    monkeypatch.setattr(host.CustomTools, 'default_runner', local)
    monkeypatch.setattr(custom_tool_sandbox, 'runner_for', lambda task_sandbox, code_sandbox: local)
