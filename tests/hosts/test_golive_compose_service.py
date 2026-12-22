"""Go live in the Docker Compose Quickstart: `docker-compose.yml` runs the Go live deployer as its `golive` service
(`hosts/golive_service.py`), so a self-hosted server takes an agent live and serves its chat page with no step on the host.

Attack-asserting: only the deployer gets the Docker socket (never the app, which runs the brain and every client's input); a served
agent gets only the providers' own keys, never the platform's database address or Studio's sign-in token; every published port is on
loopback by default; and the image the stack runs is the one the served agents run."""
import asyncio
import json
from pathlib import Path

import pytest
import yaml

from agentogami.hosts.golive_deployer import Deployer, DeployerConfig
from agentogami.hosts.golive_service import (GOLIVE_UID, ServiceRefused, config_doc, parse_ports, provider_env, provider_refs,
                                             resolver)
from test_golive_deployer import WID, Docker, Http, compose_of, enqueue, export_zip, state

ROOT = Path(__file__).resolve().parents[2]
IMAGE = 'ghcr.io/agentogami/agentogami:${AGENTOGAMI_VERSION:-latest}'
HOME = '${AGENTOGAMI_GOLIVE_HOME:-${PWD}/.golive}'
DEPLOY_FILES = ('clients/brain/deploy/prod.yaml', 'clients/brain/deploy/presets/openrouter/prod.yaml')


def stack() -> dict:
    return yaml.safe_load((ROOT / 'docker-compose.yml').read_text(encoding='utf-8'))['services']


def deploy_of(name: str) -> dict:
    return yaml.safe_load((ROOT / name).read_text(encoding='utf-8'))


def test_the_quickstart_stack_runs_the_deployer_and_the_app_writes_its_requests_to_it():
    services = stack()
    golive, app = services['golive'], services['app']
    assert golive['command'] == ['python', '-m', 'agentogami.hosts.golive_service']
    assert golive['restart'] == 'unless-stopped' and golive['init'] is True
    # the served agents' chat pages are published on this host's 127.0.0.1, where the deployer reads them back
    assert golive['network_mode'] == 'host'
    # the agents' Compose files bind-mount folders of the home: the Docker daemon reads those paths on the host, so the home is
    # mounted at the same path inside, and the service is told that path
    assert f'{HOME}:{HOME}' in golive['volumes'] and golive['environment']['AGENTOGAMI_GOLIVE_HOME'] == HOME
    assert {'golive_requests:/golive/requests', 'golive_state:/golive/state'} <= set(golive['volumes'])
    assert golive['environment']['AGENTOGAMI_GOLIVE_IMAGE'] == IMAGE
    # the app: the spool, requests read-write and the deployer's answers read-only, and the deployer's own group
    assert app['environment']['AGENTOGAMI_GOLIVE_DIR'] == '/golive'
    assert {'golive_requests:/golive/requests', 'golive_state:/golive/state:ro'} <= set(app['volumes'])
    assert app['group_add'] == [str(GOLIVE_UID)]
    # the deployer reads the same deploy file and the same provider keys as the app
    assert '${AGENTOGAMI_DEPLOY_DIR:-./clients/brain/deploy}:/app/clients/brain/deploy:ro' in golive['volumes']
    assert 'app_data:/platform:ro' in golive['volumes']
    for key in ('ANTHROPIC', 'OPENAI', 'OPENROUTER'):
        name = f'AGENTOGAMI_SECRET_{key}_API_KEY'
        assert golive['environment'][name] == app['environment'][name]


def test_only_the_deployer_gets_the_docker_socket():
    """Design go-live-d353 §2 (b): the socket is root on the host. The app runs the brain and every client's input, so it never
    has it; nor does anything else of the stack."""
    services = stack()
    holders = sorted(name for name, svc in services.items() if 'docker.sock' in json.dumps(svc.get('volumes') or []))
    assert holders == ['golive']
    assert '${DOCKER_SOCKET:-/var/run/docker.sock}:/var/run/docker.sock' in services['golive']['volumes']
    for name, svc in services.items():
        assert not svc.get('privileged'), name
        assert svc.get('network_mode') in (None, 'host') and (svc.get('network_mode') != 'host' or name == 'golive'), name


def test_every_published_port_is_on_loopback_by_default():
    services = stack()
    published = {name: svc['ports'] for name, svc in services.items() if svc.get('ports')}
    assert published == {'app': ['${STUDIO_BIND:-127.0.0.1}:${STUDIO_PORT:-8080}:8000']}


def test_the_stack_pulls_the_published_image_builds_it_when_missing_and_serves_agents_on_it():
    services = stack()
    assert {services[name]['image'] for name in ('app', 'migrate', 'golive')} == {IMAGE}
    assert services['app']['build'] == {'context': '.', 'target': 'app'}
    # one build: the other two run the image the app's build tags (Compose pulls first and builds what it cannot pull)
    assert 'build' not in services['migrate'] and 'build' not in services['golive']
    assert services['ocr']['image'] == 'ghcr.io/agentogami/agentogami-ocr:${AGENTOGAMI_VERSION:-latest}'
    assert services['ocr']['build'] == {'context': './deploy/ocr'}


def test_the_image_holds_the_golive_user_the_spool_and_docker_compose():
    dockerfile = (ROOT / 'Dockerfile').read_text(encoding='utf-8')
    assert f'useradd -u {GOLIVE_UID} -g {GOLIVE_UID} -M -s /usr/sbin/nologin golive' in dockerfile
    assert '/usr/local/libexec/docker/cli-plugins/docker-compose' in dockerfile
    assert f'chown {GOLIVE_UID}:{GOLIVE_UID} /golive/requests /golive/state' in dockerfile
    assert '.golive' in (ROOT / '.dockerignore').read_text(encoding='utf-8').split()
    assert '.golive/' in (ROOT / '.gitignore').read_text(encoding='utf-8').split()


@pytest.mark.parametrize('deploy_file', DEPLOY_FILES)
def test_the_config_names_every_provider_of_the_platform_at_its_own_address(deploy_file, tmp_path):
    deploy = deploy_of(deploy_file)
    doc = config_doc({'AGENTOGAMI_GOLIVE_IMAGE': 'ghcr.io/agentogami/agentogami:latest'}, deploy, tmp_path / 'home')
    config = DeployerConfig.model_validate(doc)
    assert {name: route.base_url for name, route in config.providers.items()} == {
        name: row['base_url'] for name, row in deploy['providers'].items()}
    assert config.ports == (8100, 8199) and config.env == 'prod' and config.image == 'ghcr.io/agentogami/agentogami:latest'
    assert str(config.spool) == '/golive' and config.home == tmp_path / 'home'
    assert config.provider_env_file == tmp_path / 'home' / 'provider.env'
    assert config.smoke_chat is False, 'a smoke chat is a model call: off unless the operator accepts its cost'
    assert config.network is None and config.ingress_network is None and config.byok_egress is None
    assert config.subnet_range == '10.231.0.0/16'
    other = config_doc({'AGENTOGAMI_GOLIVE_IMAGE': 'x', 'AGENTOGAMI_GOLIVE_SUBNETS': '10.244.0.0/16'}, deploy, tmp_path / 'home')
    assert DeployerConfig.model_validate(other).subnet_range == '10.244.0.0/16'


def test_an_agent_goes_live_on_the_config_the_service_writes(tmp_path):
    """The service's config, with no routes file (managed), serves a customer agent and rewrites the export's provider address."""
    ui = tmp_path / 'ui'
    ui.mkdir()
    for name in ('index.html', 'chat.html', 'widget.js'):
        (ui / name).write_text('<html></html>')
    environ = {'AGENTOGAMI_GOLIVE_IMAGE': 'ghcr.io/agentogami/agentogami:latest', 'AGENTOGAMI_ENV': 'dev',
               'AGENTOGAMI_UI_DIR': str(ui), 'AGENTOGAMI_GOLIVE_PORTS': '18601-18619'}
    doc = config_doc(environ, deploy_of(DEPLOY_FILES[1]), tmp_path / 'home', spool=tmp_path / 'spool')
    (tmp_path / 'golive.yaml').write_text(yaml.safe_dump(doc))
    holder = []
    deployer = Deployer(DeployerConfig.model_validate(doc), docker=Docker(), http=Http(holder), port_free=lambda port: True,
                        log=lambda line: None, routes_file=tmp_path / 'golive.routes.yaml')
    holder.append(deployer)
    rid = enqueue(deployer, data=export_zip(providers=('openrouter',)))
    deployer.tick()
    live = state(deployer)
    assert live.status == 'live', live.reason
    assert live.chat_url == 'http://127.0.0.1:18601/chat'
    served = yaml.safe_load((deployer.config.home / WID / 'versions' / rid / 'project' / 'deploy' / 'dev.yaml').read_text())
    assert served['providers']['openrouter']['base_url'] == 'https://openrouter.ai/api/v1'
    assert compose_of(deployer, rid)['services']['ui']['ports'] == ['127.0.0.1:18601:8080']


def test_a_served_agent_gets_the_providers_keys_and_nothing_else_of_the_environment():
    deploy = deploy_of(DEPLOY_FILES[0])
    environ = {'AGENTOGAMI_SECRET_ANTHROPIC_API_KEY': 'sk-ant-one', 'AGENTOGAMI_SECRET_OPENROUTER_API_KEY': 'sk-or-two',
               'AGENTOGAMI_SECRET_POSTGRES_DSN': 'postgresql+psycopg://agentogami:pw@postgres:5432/agentogami',
               'AGENTOGAMI_SECRET_BRAIN_PROD_CLIENT_TOKEN': 'agm-local-dev-token', 'AGENTOGAMI_SECRET_GOOGLE_CLIENT_SECRET': 'g'}
    text, missing = provider_env(deploy, resolver(environ, Path('/nonexistent/provider-keys.json')))
    assert text == 'AGENTOGAMI_SECRET_ANTHROPIC_API_KEY=sk-ant-one\nAGENTOGAMI_SECRET_OPENROUTER_API_KEY=sk-or-two\n'
    assert missing == ['openai_api_key'], 'a key that is not set is named, never written empty'
    for leaked in ('postgres', 'agm-local-dev-token', 'GOOGLE'):
        assert leaked not in text
    assert provider_refs(deploy) == {'anthropic': 'anthropic_api_key', 'openai': 'openai_api_key',
                                     'openrouter': 'openrouter_api_key'}


def test_a_value_that_would_add_a_line_to_the_env_file_is_refused():
    deploy = deploy_of(DEPLOY_FILES[1])
    text, missing = provider_env(deploy, lambda secret: 'sk-or-x\nAGENTOGAMI_SECRET_POSTGRES_DSN=elsewhere')
    assert (text, missing) == ('', ['openrouter_api_key'])


def test_a_key_set_in_studio_wins_over_the_environment_as_it_does_for_the_platform(tmp_path):
    from agentogami.hosts.provider_keys import ProviderKeys
    path = tmp_path / 'provider-keys.json'
    asyncio.run(ProviderKeys.open(path).set('openrouter_api_key', 'sk-or-v1-' + 'k' * 40, 'https://openrouter.ai/api/v1'))
    resolve = resolver({'AGENTOGAMI_SECRET_OPENROUTER_API_KEY': 'local-compose-set-openrouter-api-key',
                        'AGENTOGAMI_SECRET_OPENAI_API_KEY': 'sk-env'}, path)
    assert resolve('openrouter_api_key') == 'sk-or-v1-' + 'k' * 40
    assert resolve('openai_api_key') == 'sk-env' and resolve('anthropic_api_key') is None


@pytest.mark.parametrize('value', ['', '8100', '8199-8100', '80-90', '8100-70000', 'a-b'])
def test_a_port_range_that_cannot_serve_is_refused_by_name(value):
    with pytest.raises(ServiceRefused, match='AGENTOGAMI_GOLIVE_PORTS'):
        parse_ports(value)


def test_the_config_needs_the_image_the_stack_runs():
    with pytest.raises(ServiceRefused, match='AGENTOGAMI_GOLIVE_IMAGE'):
        config_doc({}, deploy_of(DEPLOY_FILES[1]), Path('/srv/golive'))


@pytest.mark.parametrize('deploy_file', DEPLOY_FILES)
def test_the_studio_token_of_each_shipped_deploy_file_is_the_servers_operator(deploy_file):
    """With no developer gateway (the Quickstart's case), a live agent's chat page is on this server's 127.0.0.1, which Go live shows
    only to the operator (hosts/golive.py `LiveView`). The person holding the Studio token runs the server: both presets say so."""
    token = deploy_of(deploy_file)['identity']['tokens'][0]
    assert token['token'] == {'secret': 'brain/prod/client_token'}
    assert 'operator' in token['scopes'] and 'operator' in token['roles']


def test_a_served_agent_on_the_stacks_image_starts_without_the_brains_task_sandbox():
    """Live run, 2026-12-21: a served agent runs the stack's own image with `/tmp` as a tmpfs, so the image's
    `AGENTOGAMI_TASK_SANDBOX_CONFIG` pointed it at a staging folder that is not there and it never turned healthy ("requires a valid
    explicit pinned sandbox configuration"). A served agent never has the brain's sandbox (the deployer refuses `exec` and `tasks`):
    only the stack's app service names the file, and the image does not."""
    dockerfile = (ROOT / 'Dockerfile').read_text(encoding='utf-8')
    env_lines = [line for line in dockerfile.splitlines() if 'AGENTOGAMI_TASK_SANDBOX_CONFIG' in line and not line.lstrip().startswith('#')]
    assert env_lines == [], env_lines
    assert stack()['app']['environment']['AGENTOGAMI_TASK_SANDBOX_CONFIG'] == '/app/task-sandbox.json'
    assert 'AGENTOGAMI_TASK_SANDBOX_CONFIG' not in json.dumps(stack()['golive'])
