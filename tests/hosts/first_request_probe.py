"""RF-23 review (minor, I9): measure the brain's first model request in tests/hosts/test_context_pressure.py [brain], reproducibly.

A pytest plugin, never collected as tests. It records the gateway's own estimate of each request (`gateway.model.estimate_request_tokens`,
plus `FRAMING_TOKENS`) and prints the first one's figures at the end. Under `AGENTOGAMI_BRAIN_PROMPT` other than the default it runs the
test on a copy of clients/brain whose agent.yaml the writer made for that prompt (the shipped file is the default's), as a stack on
that prompt would.

    AGENTOGAMI_PG_PORT=55498 ~/agentogami-env/lane-pytest.sh rf-b <log> \\
        "tests/hosts/test_context_pressure.py::test_context_limit_keeps_partial_after_actual_spills[brain]" -q -s \\
        -p tests.hosts.first_request_probe
    AGENTOGAMI_BRAIN_PROMPT=p11 <the same command>      # the rollback (the default, unset, is p12)

With `FIRST_REQUEST_TOOLS_OUT=<file.json>` it also writes the first request's tools one by one (name, description words, the
description's and the schema's tokens), as the gateway counts them (TD-1's size table).
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
_SEEN: list[tuple[int, int, int, int]] = []


@pytest.hookimpl(tryfirst=True)
def pytest_sessionstart(session):
    import agentogami.kernel.gateway.model as gateway
    from agentogami.kernel.events import estimate
    original = gateway.estimate_request_tokens

    def recording(messages, parameters):
        total = original(messages, parameters)
        instructions = estimate.estimate_tokens_rough(estimate._instructions(messages, parameters))
        tools = sum(estimate._tool_tokens(tool) for tool in (*parameters.function_tools, *parameters.output_tools))
        _SEEN.append((total, instructions, tools, len(parameters.function_tools)))
        out = os.environ.get("FIRST_REQUEST_TOOLS_OUT")
        if out and len(_SEEN) == 1:   # TD-1: the first request's tools one by one, for the size table
            import json
            Path(out).write_text(json.dumps([{
                "name": tool.name, "words": len((tool.description or "").split()),
                "description": estimate.estimate_tokens_rough(tool.name + (tool.description or "")),
                "schema": estimate.estimate_tokens_rough(estimate._json(tool.parameters_json_schema)),
                "total": estimate._tool_tokens(tool)} for tool in parameters.function_tools], indent=1), encoding="utf-8")
        return total
    gateway.estimate_request_tokens = recording


def pytest_runtest_setup(item):
    from brain.tool_text import DEFAULT_BRAIN_PROMPT, PROMPT
    if PROMPT == DEFAULT_BRAIN_PROMPT or "brain" not in item.name or item.module.__name__.split(".")[-1] != "test_context_pressure":
        return
    root = Path(tempfile.mkdtemp(prefix=f"first-request-{PROMPT}-"))
    copy = root / "clients" / "brain"
    shutil.copytree(REPO / "clients" / "brain", copy, ignore=shutil.ignore_patterns("__pycache__"))
    done = subprocess.run([sys.executable, str(REPO / "tests" / "kernel" / "compose" / "brain_client_writer.py"), "--write", "--out",
                           str(copy / "agent.yaml")], capture_output=True, text=True, env=dict(os.environ), timeout=180)
    assert done.returncode == 0, done.stderr[-2000:]
    item.module.ROOT = root


def pytest_sessionfinish(session, exitstatus):
    import agentogami.kernel.gateway.model as gateway
    from brain.tool_text import PROMPT
    if not _SEEN:
        print("\nFIRST-REQUEST none recorded")
        return
    total, instructions, tools, count = _SEEN[0]
    print(f"\nFIRST-REQUEST prompt={PROMPT}: estimate={total} + framing {gateway.FRAMING_TOKENS} = {total + gateway.FRAMING_TOKENS} "
          f"(instructions {instructions}, tools {tools} over {count} tools)")
