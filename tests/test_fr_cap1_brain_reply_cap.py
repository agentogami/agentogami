"""FR-CAP1: the designer's own reply cap is the owner's G7-R5 number, 8 192.

G7-R5 (the owner, 2026-10-04): "if any brain call stopped at max_tokens, raise
the brain host's own output cap to 8192". G7 never stopped there; real use did
on 2026-10-06: two designer replies in one workspace stopped at the engine's
4 096 (shared with the gateway's thinking) while sending about ten design
calls, so none ran (streaming C1) and the user saw "partial work" twice.

The client agents keep the engine default (4 096). The legacy env-driven factory
(`scripts/models.py`: `BRAIN_MAX_TOKENS`, `make_model`) and its `AnthropicClient`
were retired in 05.74. The cap is the agent file's `max_output_tokens` now; the
request carrying the role's own limit on the wire, for the brain (8 192, on both
picks) and the client agents (4 096), is held by
`tests/kernel/gateway/test_provider_config.py::test_the_shipped_roles_build_and_reach_anthropic_on_the_census`.
Offline: nothing here makes a call.
"""

from __future__ import annotations

from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]


def test_the_platform_designer_gets_the_raised_cap() -> None:
    from agentogami.hosts.client import load_client
    brain = load_client(_REPO_ROOT / "clients" / "brain", "dev")
    # Round 17: the brain's own limit is 32,000; a new draft of a
    # built agent still starts from at most 8,192 (`designer_hooks`, (a): every other agent keeps the default)
    assert brain.spec.models["main"].max_output_tokens == 32_000
