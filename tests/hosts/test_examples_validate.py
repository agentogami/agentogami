"""Offline composition & secret-scan verification for all shipped examples and the 1-key OpenRouter Brain preset."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

from agentogami.capabilities.catalog import CATALOG
from agentogami.contracts import Profile
from agentogami.hosts.check import check_client
from agentogami.hosts.client import load_client
from agentogami.hosts.requirements import profile_requirements
from agentogami.kernel.compose import load_agent_spec, load_deploy, scan_client, validate

REPO = Path(__file__).resolve().parents[2]

EXPECTED_STANDALONE_WRITE_FIXTURE = {
    "approved_action": ["tools.workorders.create.fixtures"],
    "refund_approval_desk": ["tools.orders.issue_refund.fixtures"],
}


@pytest.mark.parametrize(
    "example_name",
    [
        "assist_minimal",
        "approved_action",
        "rag_docs_support",
        "sql_readonly_analyst",
        "refund_approval_desk",
    ],
)
def test_every_shipped_example_composes_and_has_no_inline_secrets(example_name: str, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = REPO / "examples" / example_name
    assert (folder / "agent.yaml").is_file()
    assert scan_client(folder).problems == ()
    deploy_path = folder / "deploy" / "dev.yaml"
    if not deploy_path.is_file():
        deploy_path = REPO / "examples" / "assist_minimal" / "deploy" / "dev.yaml"
    monkeypatch.syspath_prepend(str(folder))
    sys.modules.pop("tools", None)
    try:
        spec = load_agent_spec(folder / "agent.yaml")
        deploy = load_deploy(deploy_path)
        verdict = validate(
            spec,
            deploy,
            catalog=CATALOG,
            act_requirements=profile_requirements(spec.profile),
            _client_root=folder,
        )
        if spec.profile is Profile.ASSIST:
            assert verdict.ok, verdict.refusals
        else:
            # Single-file act examples omit a separate tests/ lost-response fixture module; every other spec & deploy rule must pass.
            assert [r.where for r in verdict.refusals] == EXPECTED_STANDALONE_WRITE_FIXTURE[example_name], verdict.refusals
    finally:
        sys.modules.pop("tools", None)


def test_brain_single_key_openrouter_deploy_preset_validates_cleanly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    brain_root = REPO / "clients" / "brain"
    monkeypatch.chdir(brain_root)
    preset_dir = brain_root / "deploy" / "presets" / "openrouter"
    assert (preset_dir / "prod.yaml").is_file() and (preset_dir / "prod.models.yaml").is_file()
    staged = tmp_path / "brain"
    staged.mkdir()
    shutil.copy2(brain_root / "agent.yaml", staged / "agent.yaml")
    shutil.copytree(brain_root / "skills", staged / "skills")
    shutil.copytree(preset_dir, staged / "deploy")

    client = load_client(staged, "prod")
    assert client.deploy.environment == "prod"
    assert list(client.deploy.providers) == ["openrouter"]
    assert client.deploy.providers["openrouter"].api_key.secret == "openrouter_api_key"
    assert dict(client.deploy.roles) == {"judge": "openrouter:openai/gpt-5.4-mini"}
    for role_spec in client.spec.models.values():
        assert role_spec.model.startswith("openrouter:")
        assert all(fb.startswith("openrouter:") for fb in role_spec.fallback)
    report = check_client(staged, "prod")
    assert report.file_refusals == ()
    assert report.validation is not None
    # Identical to test_brain_prod.py: standalone check without a live host execution binding reports only execution-backend.
    assert [r.where for r in report.validation.refusals] == ["profile.requires.execution-backend"], report.validation.refusals
    assert scan_client(brain_root).problems == ()
