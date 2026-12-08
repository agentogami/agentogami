"""The context tests' harness (T02.95; compose-context.md sections 4 and 6): the assist example run on the
census transport, and what each request carried as its instructions.

- Compose (02.90) is the only builder of kernel agents, so a context test builds through it: the
  `Composer`, the seeded run, the dict secrets, the fixed ceiling and the census transport that
  teaches a tool call are the compose tests' own (`tests/kernel/compose/compose_harness.py`), imported
  from their folder, as `tests/kernel/compose/compose_harness.py` imports the budget tests'.
- `conversation` runs the example for two requests (a tool call, then an answer), so a test can see
  the first request and a later one of one run.
- `instructions_of` reads the instructions out of the HTTP body a request sent, on either wire, so
  a test sees what the provider received and never what compose meant to send.

Every async step runs through `BudgetDb.run` on its own loop (rule 5).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
from pydantic_ai.usage import UsageLimits

_COMPOSE_TESTS = str(Path(__file__).resolve().parents[1] / "compose")
if _COMPOSE_TESTS not in sys.path:
    sys.path.insert(0, _COMPOSE_TESTS)

from compose_harness import (  # noqa: E402
    AGENT_YAML,
    DEV_YAML,
    EXAMPLE,
    BudgetDb,
    ToolCallCensus,
    ToolUse,
    composer,
    migrated_budget_db,
    run_deps,
    tools_on_path,
)

from agentogami.contracts import AgentSpec  # noqa: E402
from agentogami.kernel.compose import DeploySpec, load_agent_spec, load_deploy  # noqa: E402
from agentogami.kernel.state import SqlUnitOfWorkFactory  # noqa: E402
from agentogami.testing.census.models import CensusWire, SentRequest, Text  # noqa: E402

__all__ = [
    "AGENT_YAML",
    "EXAMPLE",
    "BudgetDb",
    "conversation",
    "example",
    "instructions_of",
    "migrated_budget_db",
    "tools_on_path",
]

LIMITS = UsageLimits(count_tokens_before_request=False)
"""What runtime (02.32) passes at `iter()`: the agent constructor takes no usage limits."""
PROMPT = "How many words are in: the quick brown fox"


def example(**changes: Any) -> AgentSpec:
    """The assist example with `changes` to its top-level keys."""
    raw = load_agent_spec(AGENT_YAML).model_dump(mode="json")
    raw.update(changes)
    return AgentSpec.model_validate(raw)


def _on_wire(deploy: DeploySpec, wire: CensusWire) -> DeploySpec:
    """The dev file with its provider on `wire` (the provider keeps its name, so the example's role
    `anthropic:claude-sonnet-4-6` still resolves; only the wire and its base URL change)."""
    raw = deploy.model_dump(mode="json")
    if wire == "openai":
        raw["providers"]["anthropic"].update(wire="openai", base_url="https://api.openai.com/v1")
    return DeploySpec.model_validate(raw)


def conversation(db: BudgetDb, spec: AgentSpec, *, wire: CensusWire = "anthropic", assembles: int = 1) -> list[str]:
    """The instructions of every request sent, in order, by `assembles` agents that one fresh
    `Composer` assembled from `spec`, each run through two requests: the model calls the example's
    tool, then answers. The census transport answers; no model is called."""
    turns = [ToolUse("text.word_count", {"text": "the quick brown fox"}), Text("It has 4 words.")] * assembles
    census = ToolCallCensus(wire, turns)  # type: ignore[arg-type]
    runs = [db.seed_run() for _ in range(assembles)]  # sync: it runs its own loop, so never inside `go`

    async def go(engine: Any) -> None:
        made = composer(
            SqlUnitOfWorkFactory(engine),
            deploy=_on_wire(load_deploy(DEV_YAML), wire),
            http_client=httpx.AsyncClient(transport=census),
        )
        ref = await made.register(spec)
        for run in runs:
            assembled = await made.assemble(ref)
            await assembled.engine.run(PROMPT, deps=run_deps(run, assembled.ceiling), usage_limits=LIMITS)

    db.run(go)
    return [instructions_of(request, wire) for request in census.requests]


def instructions_of(request: SentRequest, wire: CensusWire) -> str:
    """The instructions `request` carried over HTTP: Anthropic's `system` (text or a list of text
    blocks), or the system and developer messages of a Chat Completions body, joined by a blank line."""
    body = json.loads(request.body)
    if wire == "anthropic":
        system = body.get("system", "")
        blocks = [system] if isinstance(system, str) else [block["text"] for block in system]
    else:
        blocks = []
        for message in body["messages"]:
            if message["role"] not in ("system", "developer"):
                continue
            content = message["content"]
            blocks += [content] if isinstance(content, str) else [part["text"] for part in content]
    return "\n\n".join(blocks)
