"""A4 context pressure after D143's real individual and aggregate result spills."""

import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest
from pydantic_ai.messages import ModelMessagesTypeAdapter, ToolReturnPart
from sqlalchemy import select

from agentogami.contracts import AgentSpec
from agentogami.hosts.client import load_client
from agentogami.hosts.new import create_client
from agentogami.kernel.compose import DeploySpec
from agentogami.kernel.dispatch.spill import result_tokens, step_budget
from agentogami.kernel.state import tables
from agentogami.testing.reference.harness import CLIENT_ROOT, ReferenceKernel

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _isolate_context_client_modules():
    # Real client imports must not replace another test's generic tools module
    # or leave generated packages pointing at a subsequently removed temp tree.
    prefixes = ("tools", "context_generated", "context_retrieval_fake", "context_retrieval_http")
    def selected(name):
        return any(name == prefix or name.startswith(prefix + ".") for prefix in prefixes)
    saved = {name: module for name, module in sys.modules.items() if selected(name)}
    for name in saved:
        del sys.modules[name]
    try:
        yield
    finally:
        for name in list(sys.modules):
            if selected(name):
                del sys.modules[name]
        sys.modules.update(saved)


# "brain-p11" is the rollback's absolute bound (review of the p12 default flip, minor 4): the brain at AGENTOGAMI_BRAIN_PROMPT=p11 with its
# committed agent.yaml (clients/brain/rollback/agent.p11.yaml) must keep its first request inside the same 32,000-token window, so a
# growth shared by both prompts cannot break the rollback unseen. It runs in the p11 process (tests/test_brain_prompt_variants.py).
@pytest.mark.parametrize("client_name", ["reference", "minimal", "generated", "brain", "retrieval-fake", "retrieval-http",
                                         pytest.param("brain-p11", marks=pytest.mark.prompt_p11)])
def test_context_limit_keeps_partial_after_actual_spills(pg_schema, tmp_path, monkeypatch, client_name):
    catalog = None
    if client_name == "reference":
        client, read = load_client(CLIENT_ROOT, "dev"), "lookup_order"
    elif client_name in {"minimal", "brain", "brain-p11"}:
        folder = ROOT / ("clients/brain" if client_name.startswith("brain") else "examples/assist_minimal")
        if client_name == "brain-p11":   # a copy holding the committed p11 file, as a rollback stack has it
            import shutil
            from clients.brain.host_states import match_process_prompt
            copy = tmp_path / "brain-p11-client"
            shutil.copytree(folder, copy, ignore=shutil.ignore_patterns("__pycache__"))
            match_process_prompt(copy)
            folder = copy
        client = load_client(folder, "dev")
        read = "research_what_is_built" if client_name.startswith("brain") else "text.word_count"
    else:
        folder = tmp_path / "context-client"
        create_client(f"context-{client_name}", folder)
        client, read = load_client(folder, "dev"), "text.word_count"
        if client_name.startswith("retrieval-"):
            spec = client.spec.model_dump(mode="json")
            spec["capabilities"] = {"retrieval": {"index": "manuals"}}
            client = replace(client, spec=AgentSpec.model_validate(spec))
            if client_name == "retrieval-fake":
                from agentogami.testing.fakes.capability_catalog import CATALOG
                catalog = CATALOG
            else:
                deploy = client.deploy.model_dump(mode="json")
                deploy["capabilities"] = {"retrieval": {"indexes": {"manuals": {
                    "scheme": "https", "host": "declared.client.test", "credential": {"secret": "declared-client-key"},
                }}}}
                client = replace(client, deploy=DeploySpec.model_validate(deploy))
    # The real CLI puts these paths on sys.path before importing client modules.
    monkeypatch.syspath_prepend(str(client.root))
    if (client.root / "src").is_dir():
        monkeypatch.syspath_prepend(str(client.root / "src"))
    if client_name.startswith("brain"):
        # The shipped operator profile requires a trusted execution backend; supply the
        # same inert pinned configuration as clients/brain/test_asgi_brain.py (never launched).
        import agentogami.testing.reference.harness as reference
        from agentogami.hosts.task_sandbox import configured_task_sandbox
        digest = "sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e"
        config = tmp_path / "task-sandbox.json"
        config.write_text(json.dumps({"image_digest": digest, "image": "python@" + digest,
            "staging_root": str(tmp_path), "limits": {"cpus": 1.0, "memory_bytes": 64 * 1024 * 1024,
                "max_processes": 24, "wall_time_s": 20.0, "output_bytes": 4096},
            "scratch_quota_bytes": 5 * 1024 * 1024, "manifest_limit_bytes": 65536,
            "sandbox_python": "python"}), encoding="utf-8")
        sandbox = configured_task_sandbox({"AGENTOGAMI_TASK_SANDBOX_CONFIG": str(config)})
        original_open = reference.open_kernel
        from agentogami.hosts.product import ProductServices

        def opened(*a, **kw):
            kw.setdefault("products", ProductServices(tmp_path / "context-products"))
            return original_open(*a, **kw, _task_sandbox=sandbox)
        monkeypatch.setattr(reference, "open_kernel", opened)
    kernel = ReferenceKernel(pg_schema, client=client, catalog=catalog, observed_read=read)
    scopes = {"lookup_order": {"orders.read"}, "research_what_is_built": {"tools.read"}, "text.word_count": {"text.read"}}
    kernel.principal = kernel.principal.model_copy(update={"scopes": frozenset(scopes[read])})
    result = kernel.run_limit("context")
    census = kernel.model_census(result.run_id)
    assert (result.status, result.limit_reason) == ("limit_reached", "context"), (
        client_name, result.status, result.limit_reason, result.output, len(census.http_requests))
    assert result.output == result.partial == "Section one is written."
    assert len(census.http_requests) == len(census.attempts) == 1 and census.mismatches() == []
    first = json.loads(census.http_requests[0].sent.body)
    assert not any(block.get("type") == "tool_result" for message in first["messages"]
                   for block in message["content"] if isinstance(block, dict))
    frontier = kernel.frontier(result.run_id)
    assert frontier.response_persisted and frontier.tool_calls_counted == 3
    assert len([event for event in kernel.outbox(result.run_id) if event["type"] == "tool.audited"]) == 3

    async def history(engine):
        async with engine.connect() as connection:
            return list((await connection.execute(select(tables.messages.c.payload).where(
                tables.messages.c.client_id == kernel.client_id, tables.messages.c.run_id == result.run_id,
            ).order_by(tables.messages.c.idx))).scalars())
    messages = ModelMessagesTypeAdapter.validate_python(kernel._on_store(history))
    returns = [part for message in messages for part in message.parts if isinstance(part, ToolReturnPart)]
    assert len(returns) == 3
    assert all(part.content.startswith("<persisted-output>") and "60,000 characters" in part.content for part in returns)
    assert all(result_tokens(part) <= 20_000 for part in returns)
    assert sum(result_tokens(part) for part in returns) <= step_budget(64_000)
