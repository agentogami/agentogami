"""Go live for an agent that runs on its owner's own provider key (`ServeRequest.byok`, `golive_deployer._byok_rows`). Docker and HTTP
are stand-ins, as in `test_golive_deployer.py`.

Attack-asserting: the served agent never holds its owner's key, nor the platform secret its egress token is derived from, nor its own
gateway secret; every provider row of its main model points at the platform's egress proxy for its own workspace, at zero platform
prices, so its chain has no platform link; a server without the egress route, or an export whose embedding shares the main model's
row, is refused by name and nothing starts. The served host reads the rewritten files (`route_models.load_route_models`).
"""
import json
import stat
from pathlib import Path

import pytest
import yaml
from test_golive_deployer import WID, compose_of, deployer_of, enqueue, export_zip, state

from agentogami.hosts.byok_egress import egress_token, workspace_gateway_secret
from agentogami.hosts.golive_spool import ByokServe
from agentogami.hosts.route_models import RouteModelsRefused, load_route_models
from agentogami.kernel.compose import load_deploy

MASTER = 'platform-gateway-master-fake-0123456789abcdef'   # a literal fake, never a real credential
OWNER_KEY = 'sk-or-owner-own-key-fake-0123456789'          # the owner's key: only the platform app's vault ever holds it
EGRESS = {'url': 'http://platform-app:8000'}
BYOK = ByokServe(provider_id='openrouter', wire='openai', model_id='openai/gpt-4.1-mini', window=1_047_576, max_output=2048)


def _row(window: int = 200_000, cache: str = 'auto') -> dict:
    return {'window': window, 'max_output': 64_000, 'cache': cache, 'cache_checked': '2026-11-01',
            'prices': {'currency': 'USD', 'input': 5_000_000, 'output': 25_000_000, 'cache_read': 500_000, 'cache_write': 6_250_000},
            'price_source': 'list price', 'price_date': '2026-11-06'}


def _export(embedding: str = 'openrouter:baai/bge-m3') -> bytes:
    data = export_zip(providers=('anthropic', 'openrouter'), agent_extra={'models': {
        'main': {'model': 'anthropic:claude-opus-4-6', 'max_output_tokens': 8192, 'fallback': ['anthropic:claude-sonnet-4-6']},
        'embedding': {'model': embedding}}})
    import io
    import zipfile
    source = zipfile.ZipFile(io.BytesIO(data))
    deploy = json.loads(source.read('deploy/dev.yaml'))
    deploy['providers']['anthropic']['models'] = {'claude-opus-4-6': _row(cache='on'), 'claude-sonnet-4-6': _row()}
    deploy['providers']['openrouter']['models'] = {'baai/bge-m3': _row(8192)}
    deploy['providers']['openrouter']['wire'] = 'openai'
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        for item in source.infolist():
            archive.writestr(item, json.dumps(deploy) if item.filename == 'deploy/dev.yaml' else source.read(item))
    return buffer.getvalue()


def _deployer(tmp_path: Path, **over):
    secret = tmp_path / 'egress.secret'
    secret.write_text(MASTER + '\n')
    secret.chmod(0o600)
    (tmp_path / 'providers.env').write_text('LEGACY_ANTHROPIC_API_KEY=sk-platform-fake-000\n')
    return deployer_of(tmp_path, byok_egress={**EGRESS, 'secret_file': secret}, **over)


def _texts(root: Path) -> dict[str, str]:
    return {str(path): path.read_text(errors='replace') for path in root.rglob('*') if path.is_file() and not path.is_symlink()}


def test_a_byok_agent_is_served_through_the_egress_proxy_and_holds_no_key_and_no_platform_secret(tmp_path):
    deployer = _deployer(tmp_path)
    rid = enqueue(deployer, data=_export(), byok=BYOK)
    assert deployer.tick() == [rid]
    assert state(deployer).status == 'live'
    version = deployer.config.home / WID / 'versions' / rid
    deploy = yaml.safe_load((version / 'project' / 'deploy' / 'dev.yaml').read_text())
    anthropic, openrouter = deploy['providers']['anthropic'], deploy['providers']['openrouter']
    assert anthropic['base_url'] == f'http://platform-app:8000/internal/byok-egress/{WID}/openrouter'
    assert (anthropic['wire'], anthropic['api_key'], anthropic['unbilled_errors_source']) == (
        'openai', {'secret': 'byok_egress_token'}, None)
    for model in anthropic['models'].values():
        assert model['prices'] == {'currency': 'USD', 'input': 0, 'output': 0, 'cache_read': 0, 'cache_write': 0}
        assert (model['window'], model['max_output'], model['cache']) == (1_047_576, 2048, 'auto') and 'cache_checked' not in model
    assert openrouter['base_url'] == 'http://gateway:9000/api/openrouter/v1', 'the embedding stays the platform\'s, as in Studio'
    route = yaml.safe_load((version / 'project' / 'deploy' / 'dev.route.yaml').read_text())
    assert route == {'models': {'anthropic': {'claude-opus-4-6': 'openai/gpt-4.1-mini', 'claude-sonnet-4-6': 'openai/gpt-4.1-mini'}}}
    # the agent's env: the egress token only, in its own 0600 file
    byok_env = version / 'byok.env'
    assert stat.S_IMODE(byok_env.stat().st_mode) == 0o600
    assert byok_env.read_text() == f'AGENTOGAMI_SECRET_BYOK_EGRESS_TOKEN={egress_token(MASTER, WID)}\n'
    app = compose_of(deployer, rid)['services']['aklive-aaaaaaaaaaaa-app']
    assert app['env_file'][-2:] == [str(tmp_path / 'providers.env'), str(byok_env)] and 'gateway' in app['networks']
    # attack: nothing the agent or anyone reading the deployer's records can see holds the owner's key, the platform secret, or
    # the agent's own gateway secret (the platform's assertion to the agent)
    seen = {**_texts(deployer.config.home / WID), **_texts(deployer.config.spool)}
    for name, text in seen.items():
        assert OWNER_KEY not in text and MASTER not in text and workspace_gateway_secret(MASTER, WID) not in text, name
    assert egress_token(MASTER, WID) != workspace_gateway_secret(MASTER, WID)


def test_the_served_host_reads_the_egress_rows_and_their_model_ids(tmp_path):
    deployer = _deployer(tmp_path)
    rid = enqueue(deployer, data=_export(), byok=BYOK)
    deployer.tick()
    project = deployer.config.home / WID / 'versions' / rid / 'project'
    deploy = load_deploy(project / 'deploy' / 'dev.yaml')
    assert load_route_models(project, 'dev', deploy) == {
        'anthropic': {'claude-opus-4-6': 'openai/gpt-4.1-mini', 'claude-sonnet-4-6': 'openai/gpt-4.1-mini'}}
    # attack: a model id mapped on a row that is neither a direct route nor the egress proxy is still refused
    (project / 'deploy' / 'dev.route.yaml').write_text(yaml.safe_dump({'models': {'openrouter': {'baai/bge-m3': 'x/y'}}}))
    with pytest.raises(RouteModelsRefused, match='not a direct route'):
        load_route_models(project, 'dev', deploy)


def test_attack_a_server_without_the_egress_route_refuses_a_byok_agent_by_name_and_starts_nothing(tmp_path):
    deployer = deployer_of(tmp_path)
    enqueue(deployer, data=_export(), byok=BYOK)
    deployer.tick()
    failed = state(deployer)
    assert failed.status == 'failed' and 'your own provider key' in failed.reason
    assert not deployer.docker.compose_files('up'), 'never served on the platform\'s keys instead'


def test_attack_an_embedding_on_the_main_models_row_is_refused_and_starts_nothing(tmp_path):
    deployer = _deployer(tmp_path)
    enqueue(deployer, data=_export(embedding='anthropic:claude-sonnet-4-6'), byok=BYOK)
    deployer.tick()
    failed = state(deployer)
    assert failed.status == 'failed' and 'embedding model shares a provider' in failed.reason
    assert not deployer.docker.compose_files('up')


def test_attack_an_unreadable_egress_secret_refuses_by_name(tmp_path):
    deployer = deployer_of(tmp_path, byok_egress={**EGRESS, 'secret_file': tmp_path / 'missing.secret'})
    enqueue(deployer, data=_export(), byok=BYOK)
    deployer.tick()
    failed = state(deployer)
    assert failed.status == 'failed' and 'egress secret of this server' in failed.reason and MASTER not in failed.reason


def test_a_request_of_an_agent_on_the_platforms_models_is_written_as_before():
    """The field is left out of the file when None, so a request without it is byte for byte what an older app wrote."""
    from agentogami.contracts import SpecRef
    from agentogami.hosts.golive_spool import ServeRequest
    spec = SpecRef(client_id='c1', name=WID, version='v1', spec_hash='1' * 64)
    plain = ServeRequest(request_id='gl-' + '0' * 32, kind='serve', reason='go_live', workspace_id=WID, spec_ref=spec, order=1,
                         requested_at='2026-12-01T00:00:00+00:00')
    assert 'byok' not in plain.dump()
    assert ServeRequest.model_validate(plain.model_copy(update={'byok': BYOK}).dump()).byok == BYOK




def test_the_live_view_names_the_owners_model_as_what_is_served_not_the_built_one(tmp_path):
    """The route record of the serving version names the build's main model (`anthropic:claude-opus-4-6`), but every row of that
    role answers with the owner's model through the egress proxy: the live view's route shows the owner's model."""
    from agentogami.hosts.golive import GoLive
    deployer = _deployer(tmp_path)
    rid = enqueue(deployer, data=_export(), byok=BYOK)
    deployer.tick()
    served = state(deployer)
    assert served.status == 'live' and served.serving_request_id == rid
    record = json.loads((deployer.config.spool / 'state' / f'{WID}.route.json').read_text())
    assert record['models']['main'] == 'anthropic:claude-opus-4-6', 'the record keeps what the build named'
    golive = GoLive(None, None, None, deployer.config.spool)
    view = golive._route_view(WID, served, None, False)
    assert view.models['main'] == 'gpt-4.1-mini' and view.models['embedding'] == 'bge-m3'
    # a serve request with no own key (an agent on the platform's models) is shown what its build named, as before
    done = golive._paths(rid)[1]
    sent = json.loads(done.read_text())
    sent.pop('byok')
    done.write_text(json.dumps(sent))
    assert golive._route_view(WID, served, None, False).models['main'] == 'Claude Opus 4.6'
