"""The judge the host pins on a self-test set the designer leaves without one.

The brain can never name a judge itself (no tool shows a provider, a model or the deploy file's digest), and criteria
cases and the safety pack's criteria classes are graded only by a pinned judge, so the deployment names one: its own
`roles.judge` (provider:model of the deploy file), else its own agent's `main` role, never a target's.
"""
from pathlib import Path

import pytest
import yaml

from agentogami.hosts.client import load_client
from agentogami.hosts.quality_judge import deployment_judge, judge_configuration_sha256
from agentogami.kernel.compose.deploy import DeploySpec

BRAIN = Path(__file__).resolve().parents[2] / 'clients' / 'brain'


# Production's judge is Terra on api.openai.com; dev keeps anthropic's Sonnet.
@pytest.mark.parametrize('env, provider, model', [('dev', 'anthropic', 'claude-sonnet-4-6'),
                                                  ('prod', 'openai', 'gpt-5.4-mini')])
def test_the_packaged_brain_deployment_pins_its_judge_role(env, provider, model):
    client = load_client(BRAIN, env)
    assert dict(client.deploy.roles) == {'judge': f'{provider}:{model}'}
    judge = deployment_judge(client.deploy, client.spec)
    assert judge == {'provider': provider, 'model': model, 'configuration_sha256':
                     judge_configuration_sha256(client.deploy, provider, model)}


def test_without_a_judge_role_the_deployment_main_role_judges_and_an_unserved_role_is_refused():
    client = load_client(BRAIN, 'dev')
    raw = yaml.safe_load((BRAIN / 'deploy' / 'dev.yaml').read_text(encoding='utf-8'))
    raw.pop('roles')
    plain = DeploySpec.model_validate(raw)
    assert deployment_judge(plain, client.spec)['model'] == client.spec.models['main'].model.partition(':')[2]
    raw['roles'] = {'judge': 'anthropic:code/no-such-model'}
    with pytest.raises(ValueError, match='roles.judge: provider:model must name a model'):
        DeploySpec.model_validate(raw)


# The judge's pin and the prices. The digests below are the packaged brain deployment's, computed from
# `clients/brain/deploy/prod.yaml` at origin/main (before the rows moved to the provider's list price); Sonnet's is also
# tests/clients/test_brain_unbilled_errors.py:JUDGE_PIN, which both files meet.
OPUS_PIN = '9473655f1efbc81c12847531db29634866cfa5eebfe04f0325d5782631ec86b5'
SONNET_PIN = '47adb476e80c9ddf5ea9db85d99386ad02e2d6e42a6566dbd6edba877d548723'
ROW = {'opus': 'claude-opus-4-6', 'sonnet': 'claude-sonnet-4-6'}


def _digest_of(raw, model):
    return judge_configuration_sha256(DeploySpec.model_validate(raw), 'anthropic', model)


def _packaged():
    return yaml.safe_load((BRAIN / 'deploy' / 'prod.yaml').read_text(encoding='utf-8'))


def test_the_packaged_judge_rows_keep_the_pin_they_had_before_the_prices_moved_to_list():
    raw = _packaged()
    assert _digest_of(raw, ROW['opus']) == OPUS_PIN
    assert _digest_of(raw, ROW['sonnet']) == SONNET_PIN


@pytest.mark.parametrize('name', ['opus', 'sonnet'])
def test_a_change_of_a_rows_prices_does_not_change_the_judge_pin(name):
    raw = _packaged()
    before = _digest_of(raw, ROW[name])
    row = raw['providers']['anthropic']['models'][ROW[name]]
    row['prices'] = {'currency': 'USD', 'input': 1, 'output': 2, 'cache_read': 3, 'cache_write': 4}
    row['price_source'] = 'another page'
    assert _digest_of(raw, ROW[name]) == before


@pytest.mark.parametrize('edit', ['model-window', 'model-output', 'base_url', 'wire', 'server', 'unbilled'])
def test_a_change_of_what_the_judge_really_sends_still_changes_the_pin(edit):
    raw = _packaged()
    provider = raw['providers']['anthropic']
    row = provider['models'][ROW['sonnet']]
    before = _digest_of(raw, ROW['sonnet'])
    if edit == 'model-window':
        row['window'] -= 1
    elif edit == 'model-output':
        row['max_output'] -= 1
    elif edit == 'base_url':
        provider['base_url'] = provider['base_url'].rstrip('/') + '/x'
    elif edit == 'wire':
        provider['wire'] = 'openai' if provider['wire'] == 'anthropic' else 'anthropic'
    elif edit == 'server':
        provider['server'] = 'ollama'
    else:
        provider['unbilled_errors_source'] += ' changed'
    assert _digest_of(raw, ROW['sonnet']) != before


def test_a_row_dated_before_the_list_prices_keeps_digesting_its_own_prices():
    """A deployment whose pins were taken with its own prices (examples/, the legacy deploy/dev.yaml) is not touched."""
    raw = _packaged()
    row = raw['providers']['anthropic']['models'][ROW['sonnet']]
    row['price_date'] = '2026-09-29'
    before = _digest_of(raw, ROW['sonnet'])
    row['prices'] = {**row['prices'], 'input': row['prices']['input'] + 1}
    assert _digest_of(raw, ROW['sonnet']) != before
