"""The judge is never silently the agent's own model (issue #168, the coordinator's addition to ).

`deployment_judge` falls back to the agent's own `main` role when the deploy file names no `judge` role, against
REFERENCE-PARAMETERS' "never the agent's own". No new model requirement: the report says so instead, in one plain line the client
(Studio's report card, `judge.own_model`) and the brain (`read_agent_quality.latest_self_test.judge`) see. Offline."""
from pathlib import Path
from types import SimpleNamespace

import yaml

from agentogami.contracts import SpecRef, SpecRejected
from agentogami.hosts.client import load_client
from agentogami.hosts.quality_judge import deployment_judge
from agentogami.hosts.quality_judge_note import OWN_JUDGE_NOTE, judge_is_agents_own
from agentogami.kernel.compose.deploy import DeploySpec
from agentogami.testing.db import run_async

BRAIN = Path(__file__).resolve().parents[2] / 'clients' / 'brain'


def kernel_of(spec, *, missing=False):
    async def snapshot(ref):
        assert type(ref) is SpecRef
        if missing:
            raise SpecRejected({'refusals': ['no spec snapshot']})
        return spec
    return SimpleNamespace(composer=SimpleNamespace(_snapshot=snapshot))


def report(spec, model):
    ref = SpecRef(client_id='c1', name=spec.name, version='1', spec_hash='a' * 64).model_dump(mode='json')
    return {'judge': {'model': model, 'calibrated': False, 'label': 'uncalibrated'}, 'pins': {'agent_spec_ref': ref}}


def test_a_deployment_without_a_judge_role_judges_with_the_agents_own_model_and_the_report_says_so():
    client = load_client(BRAIN, 'dev')
    raw = yaml.safe_load((BRAIN / 'deploy' / 'dev.yaml').read_text(encoding='utf-8'))
    raw.pop('roles')
    judge = deployment_judge(DeploySpec.model_validate(raw), client.spec)
    assert run_async(judge_is_agents_own(kernel_of(client.spec), report(client.spec, judge['model']))) is True
    assert OWN_JUDGE_NOTE == "The judge is the agent's own model, so its verdicts are weaker evidence."


def test_another_judge_model_no_judge_or_an_unreadable_agent_is_not_called_the_agents_own():
    client = load_client(BRAIN, 'dev')
    main = client.spec.models['main'].model.partition(':')[2]
    assert run_async(judge_is_agents_own(kernel_of(client.spec), report(client.spec, 'some/other-model'))) is False
    assert run_async(judge_is_agents_own(kernel_of(client.spec), report(client.spec, None))) is False
    assert run_async(judge_is_agents_own(kernel_of(client.spec, missing=True), report(client.spec, main))) is False
    assert run_async(judge_is_agents_own(SimpleNamespace(), report(client.spec, main))) is False


def test_the_report_card_wire_carries_own_model_with_a_default():
    from agentogami.hosts.report_card_routes import QualityJudge
    assert QualityJudge(model='m', calibrated=False, label='uncalibrated').own_model is False
    assert QualityJudge(model='m', calibrated=False, label='uncalibrated', own_model=True).own_model is True


def test_the_brain_reads_the_line_only_when_the_judge_is_the_agents_own_model():
    from agentogami.hosts.quality_judge_note import judge_line
    client = load_client(BRAIN, 'dev')
    main = client.spec.models['main'].model.partition(':')[2]
    assert run_async(judge_line(kernel_of(client.spec), report(client.spec, main))) == {'judge': OWN_JUDGE_NOTE}
    assert run_async(judge_line(kernel_of(client.spec), report(client.spec, 'some/other-model'))) == {}
    source = (Path(__file__).resolve().parents[2] / 'agentogami' / 'hosts' / 'brain.py').read_text(encoding='utf-8')
    assert '**(await judge_line(kernel, row.report))' in source, "read_agent_quality's latest self-test carries the line"
