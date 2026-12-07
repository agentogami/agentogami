"""The deployment's thinking level per model role, `deploy/<env>.thinking.yaml` (`hosts/thinking_levels.py`).

The file sits beside the deploy file, so the deploy file's schema and the contracts are unchanged. It is checked at start: a level
not in the set, the `embedding` role, or a level a model of a spec role's chain cannot take (the gateway's own sentence) is refused
with the place, before anything is served or sent.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from test_wiring import wiring_db  # noqa: F401  (a fixture)

from agentogami.contracts import AgentSpec
from agentogami.hosts.thinking_levels import ThinkingLevelsRefused, load_thinking_levels
import yaml
from agentogami.kernel.compose import DeploySpec, load_deploy

REPO = Path(__file__).resolve().parents[2]
OPUS, SONNET = "anthropic:claude-opus-4-6", "anthropic:claude-sonnet-4-6"
BUDGET = {"mode": "brake", "currency": "USD", "per_run": 0.5, "per_deployment_day": 50.0}


def _spec(model: str = OPUS, fallback: tuple[str, ...] = ()) -> AgentSpec:
    return AgentSpec.model_validate({
        "spec_version": 1, "name": "thinking-probe", "version": "1.0", "profile": "assist",
        "models": {"main": {"model": model, "max_output_tokens": 8192, "fallback": list(fallback)}},
        "instructions": "You answer.", "budget": BUDGET,
    })


def _root(tmp_path: Path, text: str | None) -> Path:
    (tmp_path / "deploy").mkdir()
    if text is not None:
        (tmp_path / "deploy" / "dev.thinking.yaml").write_text(text, encoding="utf-8")
    return tmp_path


_raw_deploy = yaml.safe_load((REPO / "deploy" / "dev.yaml").read_text(encoding="utf-8"))
_raw_deploy["providers"]["anthropic"]["models"]["claude-opus-5-5"] = _raw_deploy["providers"]["anthropic"]["models"]["claude-opus-4-6"]
DEPLOY = DeploySpec.model_validate(_raw_deploy)


def test_no_file_sends_every_role_as_before(tmp_path: Path) -> None:
    assert load_thinking_levels(_root(tmp_path, None), "dev", DEPLOY, _spec()) == {}


def test_the_roles_levels_are_read(tmp_path: Path) -> None:
    root = _root(tmp_path, "roles:\n  main: low\n  judge: 'off'\n  summarizer: 'off'\n")
    assert load_thinking_levels(root, "dev", DEPLOY, _spec()) == {"main": "low", "judge": "off", "summarizer": "off"}


@pytest.mark.parametrize(("text", "where", "why"), [
    ("roles:\n  main: max\n", "roles.main", "the levels are off, low, medium, high"),
    ("roles:\n  main: default\n", "roles.main", "the levels are"),
    ("roles:\n  embedding: low\n", "roles.embedding", "takes no thinking level"),
    ("levels:\n  main: low\n", "levels", "is refused"),
    ("- main\n", "thinking.yaml", "must be a mapping"),
    ("roles:\n  main: 'off'\n", "roles.main", "always thinks"),   # Opus 5.5's thinking cannot be turned off
])
def test_a_wrong_file_or_a_level_the_model_cannot_take_is_refused_at_start(
    tmp_path: Path, text: str, where: str, why: str
) -> None:
    with pytest.raises(ThinkingLevelsRefused, match=why) as refused:
        load_thinking_levels(_root(tmp_path, text), "dev", DEPLOY, _spec("anthropic:claude-opus-5-5" if why == "always thinks" else OPUS))
    assert refused.value.where.startswith("deploy/dev.thinking.yaml") and where in str(refused.value)


def test_a_fallback_that_cannot_take_the_level_is_refused_too(tmp_path: Path) -> None:
    root = _root(tmp_path, "roles:\n  main: 'off'\n")
    assert load_thinking_levels(root, "dev", DEPLOY, _spec(SONNET)) == {"main": "off"}
    with pytest.raises(ThinkingLevelsRefused, match="claude-opus-5-5.*always thinks"):
        load_thinking_levels(root, "dev", DEPLOY, _spec(SONNET, fallback=("anthropic:claude-opus-5-5",)))


def _started(wiring_db, tmp_path: Path, thinking: str) -> None:
    """Open the example client's kernel with `thinking` as its thinking file (the host's real start path)."""
    import httpx
    from wiring_harness import copy_client, key_secrets, restored_imports, settings_for

    from agentogami.hosts.bootstrap import bootstrap
    from agentogami.hosts.client import load_client, put_client_on_path
    from agentogami.hosts.wiring import open_kernel
    from agentogami.kernel.state import run_async
    from agentogami.testing.census.models import CensusTransport

    root = copy_client(tmp_path)
    (root / "deploy" / "dev.thinking.yaml").write_text(thinking, encoding="utf-8")
    settings = settings_for(wiring_db, tmp_path, root)

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=CensusTransport("anthropic", [])) as http, \
                bootstrap(settings, secrets=key_secrets()) as host:
            async with open_kernel(host, load_client(root, "dev"), http_client=http):
                pass

    with restored_imports():
        put_client_on_path(root)
        run_async(scenario())


@pytest.mark.postgres
def test_a_refused_level_stops_the_host_with_one_line_naming_the_file_and_the_reason(wiring_db, tmp_path: Path) -> None:
    """(live check ra2, defect 1): `main: minimal` stopped the container with only "the spec is refused at its validation";
    the line now names the file, the place and why."""
    from agentogami.contracts import SpecRejected
    from agentogami.hosts.refusals import refusal_for

    with pytest.raises(SpecRejected) as refused:
        _started(wiring_db, tmp_path, "roles:\n  main: minimal\n")
    line = refusal_for(refused.value, None).why
    assert "deploy/dev.thinking.yaml:roles.main" in line and "off, low, medium, high" in line


@pytest.mark.postgres
def test_an_accepted_level_is_named_in_the_start_log(wiring_db, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """One start-log line names each role's level; a start with no file says nothing."""
    with caplog.at_level("INFO", logger="agentogami.hosts"):
        _started(wiring_db, tmp_path, "roles:\n  main: low\n")
    assert [r.getMessage() for r in caplog.records if r.getMessage().startswith("thinking:")] == ["thinking: main=low"]
