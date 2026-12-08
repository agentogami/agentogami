"""M4 (full-stack run, lane B): a model run that failed on a 503 kept its hold (about USD 0.169 for three attempts) for good.

An errored response settles at 0 only when the provider's config records a source saying that its error
responses are not billed, and the hold stays otherwise. The anthropic gateway's own billing code is that source for its
Anthropic wire (a response of status 400 or above is settled with zero tokens, and the wallet is charged only for non-zero
tokens), so the brain's deploy files record it. Only a `ModelHTTPError` (a complete error response) or the provider's own error event inside a 200 stream that
reported no usage first (C2-02) settles at 0; a cut stream or a timeout keeps its hold
(`tests/kernel/gateway/test_retry_fallback.py`).
"""
from pathlib import Path

import pytest

from agentogami.kernel.compose import load_deploy

BRAIN = Path(__file__).resolve().parents[2] / "clients" / "brain"


@pytest.mark.parametrize("environment", ["dev", "prod"])
def test_the_brain_records_why_the_gateways_error_responses_are_unbilled(environment: str) -> None:
    deploy = load_deploy(BRAIN / "deploy" / f"{environment}.yaml")
    source = deploy.providers["anthropic"].unbilled_errors_source
    assert source and "Anthropic Messages API" in source
    # a provider with no verified billing rule keeps the hold on an error
    assert deploy.providers["openrouter"].unbilled_errors_source is None


JUDGE_PIN = "d158e381dfff93fdaa8e406bdddc3ee7a4c63ef826a84f5c1e1463282ea391ce"
"""The digest of the deployment's evaluation judge's record before C2-02 (computed from the file at c7517975): a staged set
pins it (`JudgeSettings.configuration_sha256`), and the judge and the critic refuse a deploy whose digest differs
("evaluation judge configuration is not the pinned one"). `unbilled_errors_source` is part of the record, so its value stays;
the wider coverage of the gateway's rule is a comment in the file."""


@pytest.mark.parametrize("environment", ["dev", "prod"])
def test_the_evaluation_judge_pin_of_the_brain_deploy_is_unchanged(environment: str) -> None:
    from agentogami.hosts.quality_judge import judge_configuration_sha256

    deploy = load_deploy(BRAIN / "deploy" / f"{environment}.yaml")
    assert judge_configuration_sha256(deploy, "anthropic", "claude-sonnet-4-6") == JUDGE_PIN
