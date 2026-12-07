"""05.37 / T05.37c native: the designer's typed-operation tool through the real kernel, composer and workspace.

A scripted model calls `propose_agent_ops` inside a real Work run; the draft is validated by the deployment's real
`compose.validate`, written to the owner's workspace, and the fix-cycle rule holds across calls. No live model.
"""
import json

import httpx
import pytest
import yaml
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from wiring_harness import settings_for

from agentogami.capabilities.knowledge.store import selected_source_id
from brain import designer_ops as ops
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall

pytestmark = pytest.mark.postgres
WORDS = 'Help café staff answer questions about our menu'


def say(text=WORDS):
    return {'kind': 'client_words', 'text': text}


async def seed_source(kernel, wid, page):
    """One page in the workspace's knowledge, stored as the brain's ingest stores it (with its workspace)."""
    from agentogami.capabilities.knowledge.store import KnowledgeChunk, KnowledgeStore
    from agentogami.contracts import TenantScope
    from agentogami.kernel.gateway.embeddings import EmbeddingVector
    scope = TenantScope(client_id=kernel.host.settings.client_id, tenant_id='t1')
    store, model = KnowledgeStore(kernel.host.engine), kernel.client.spec.models['embedding'].model.partition(':')[2]
    await store.create_index('client-knowledge', scope=scope, model_id=model, dimensions=1536)
    await store.replace_source('client-knowledge', selected_source_id({'kind': 'pages', 'workspace_id': wid}, page),
        scope=scope, kind='page', source=page, content_sha256='0' * 64, workspace_id=wid, chunks=[KnowledgeChunk(
            'menu-chunk', 'Menu', EmbeddingVector(model, 1536, (1.0,) + (0.0,) * 1535))])


def with_designer_tool(root, *more):
    """The packaged brain already registers propose_agent_ops; the token only needs the scopes its write boundary checks.
    `more`: the scopes a further tool asks of the person (Issue #112: propose_connector, propose_domain_tool)."""
    deploy_path = root / 'deploy' / 'dev.yaml'
    deploy = yaml.safe_load(deploy_path.read_text(encoding='utf-8'))
    deploy['identity']['tokens'][0]['scopes'].extend(['workspace.propose', 'workspace.notes', *more])
    deploy_path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding='utf-8')


def test_t0537c_typed_operations_are_validated_by_the_real_composer_and_three_failures_stop_the_designer(
        brain_api_db, brain_client, tmp_path):
    with_designer_tool(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'designer-workspaces')
    wid = products.create(_who(settings.client_id))
    unknown = {'op': 'add_capability', 'capability': 'telepathy', 'config': {}, 'evidence': say()}
    # P84: a bare `add_capability woocommerce` is valid now (the window has its default); a window that is not a number is not
    bad_config = {'op': 'add_capability', 'capability': 'woocommerce', 'config': {'idempotency_window_s': 'soon'}, 'evidence': say()}
    good = [{'op': 'set_purpose', 'text': 'Answer menu questions for café staff.', 'evidence': say()},
            {'op': 'set_guardrail', 'setting': 'budget_per_run', 'value': 0.5, 'evidence': say('Help café staff')}]
    script = [ToolCall('record_needs', {'statements': WORDS}), ToolCall('propose_agent_ops', {'ops': [unknown]}), ToolCall('propose_agent_ops', {'ops': [bad_config]}),
              ToolCall('propose_agent_ops', {'ops': [{**unknown, 'capability': 'mind-reading'}]}),
              ToolCall('propose_agent_ops', {'ops': good}), Text('I have to ask you something first.')]
    model = CensusTransport('anthropic', script)

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                        json={'input': f'{WORDS}. Please design it.', 'request_key': 'designer-1'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('designer', 1)
                    await kernel.runtime.execute(lease)
    from tests.hosts.test_brain_connection_services import on_the_host
    on_the_host(brain_client, scenario())
    results = [block['content'][0]['text'] for message in json.loads(model.requests[-1].body)['messages']
               for block in message.get('content', []) if isinstance(block, dict) and block.get('type') == 'tool_result']
    assert results[0].startswith('recorded S1')
    results = [json.loads(text) for text in results[1:]]
    assert [item.get('ok') for item in results] == [False, False, False, True], 'no block after three'
    assert [item.get('failed_cycles') for item in results[:3]] == [1, 2, 3]
    assert results[0]['refusals'][0]['rule'] == 'operation' and 'telepathy' in results[0]['refusals'][0]['message']
    assert results[1]['refusals'][0]['rule'] == 'capabilities', 'the real compose.validate refused the capability config'
    assert 'idempotency_window_s must be a number above 0' in results[1]['refusals'][0]['message'], 'P84: the field and its kind are named'
    assert 'refused_in_a_row' in results[2] and len(results[2]['refused_in_a_row']['reasons']) == 3
    store = products.owned(_who(settings.client_id), wid)
    state = ops.loads(store.read_file(wid, ops.DRAFT_PATH))
    assert state.failed_cycles == 0 and state.spec['instructions'] == 'Answer menu questions for café staff.'


def test_a_typed_draft_is_the_design_phase_and_its_evidence_log_is_the_review_card(brain_api_db, brain_client, tmp_path):
    """T05.37b through the production readers: the draft binds the purpose it was made for; change the purpose and the
    design, and everything after it, is out of date until the designer states the purpose again."""
    import hashlib
    from tests.hosts.test_brain_connection_services import on_the_host
    with_designer_tool(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'designer-workspaces-2')
    wid = products.create(_who(settings.client_id))
    good = [{'op': 'set_purpose', 'text': WORDS, 'evidence': say()},
            {'op': 'set_guardrail', 'setting': 'budget_per_run', 'value': 0.5, 'evidence': say('Help café staff')},
            {'op': 'record_setting', 'setting': 'tone', 'value': 'warm', 'evidence': say('answer questions')}]
    model = CensusTransport('anthropic', [ToolCall('record_needs', {'statements': WORDS}),
        ToolCall('propose_agent_ops', {'ops': good}), Text('Drafted.')])
    seen = {}

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                auth = await authenticator_for(kernel)
                app = create_app(kernel, auth, products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                        json={'input': f'{WORDS}. Please design it.', 'request_key': 'designer-2'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('designer', 1)
                    await kernel.runtime.execute(lease)
                    review = f'/api/workspaces/{wid}/designer/review'
                    before = (await api.get(review, headers=_headers())).json()
                    needs = products.owned(_who(settings.client_id), wid).read_file(wid, 'needs/user-needs.md')
                    from brain.records import purpose_of
                    ref = purpose_of(needs.encode())[1]
                    assert (await api.post(f'/api/workspaces/{wid}/purpose', headers=_headers(),
                        json={'subject_ref': ref, 'request_id': 'purpose-1'})).status_code == 200
                    confirmed = (await api.get(review, headers=_headers())).json()
                    store = products.owned(_who(settings.client_id), wid)
                    store.write_file(wid, 'needs/user-needs.md', needs + '- [S2] Also take bookings\n', authority='brain')
                    changed = (await api.get(review, headers=_headers())).json()
                    seen.update(before=before, confirmed=confirmed, changed=changed)
    on_the_host(brain_client, scenario())
    states = lambda card: [(item['phase'], item['status']) for item in card['phases']][:4]
    # Learn does not wait for the purpose card (the build card confirms it); the typed draft is the design either way
    assert states(seen['before']) == [('understand', 'passed'), ('learn', 'passed'), ('design', 'passed'), ('build', 'open')], \
        'the draft is the design whether or not the purpose card was answered'
    assert states(seen['confirmed']) == [('understand', 'passed'), ('learn', 'passed'), ('design', 'passed'), ('build', 'open')]
    assert [(row['setting'], row['kind']) for row in seen['confirmed']['evidence']] == [
        ('purpose', 'client_words'), ('budget_per_run', 'client_words'), ('tone', 'client_words')]
    # Recording another need does not move the purpose, so nothing is asked or redone
    assert states(seen['changed']) == states(seen['confirmed'])
    assert seen['changed']['current_phase'] == seen['confirmed']['current_phase']


def test_the_designer_sees_the_phase_status_every_turn_and_is_never_nudged_for_lessons(brain_api_db, brain_client, tmp_path):
    """Layer 7: where the client is, derived from engine records, as one status line. Lessons are optional:
    a passed phase injects no nudge, before or after an update_lessons call."""
    import hashlib
    from tests.hosts.test_brain_connection_services import on_the_host
    with_designer_tool(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'designer-workspaces-3')
    wid = products.create(_who(settings.client_id))
    store = products.owned(_who(settings.client_id), wid)
    store.write_file(wid, 'needs/user-needs.md', f'- [S1] {WORDS}\n', authority='brain')
    lessons = '- Quote the client exactly — a paraphrase is refused as evidence.\n'
    model = CensusTransport('anthropic', [ToolCall('update_briefing', {'text': 'Next: confirm the purpose'}), Text('One.'),
                                          ToolCall('update_lessons', {'text': lessons}), Text('Two.'), Text('Three.')])
    bodies = []

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    async def turn(text, key):
                        started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(), json={'input': text, 'request_key': key})
                        assert started.status_code == 202, started.text
                        before = len(model.requests)
                        [lease] = await kernel.runtime._claim_for_worker('phases', 1)
                        await kernel.runtime.execute(lease)
                        bodies.append((model.requests[before].body.decode('utf-8'), model.requests[-1].body.decode('utf-8')))
                    await turn('Hello', 't1')                                     # purpose not yet confirmed by the client
                    ref = 'sha256:' + hashlib.sha256(WORDS.encode()).hexdigest()   # The purpose statement alone
                    assert (await api.post(f'/api/workspaces/{wid}/purpose', headers=_headers(),
                        json={'subject_ref': ref, 'request_id': 'p1'})).status_code == 200
                    await turn('Go on', 't2')                                     # Learn passed: one lessons update owed, and written
                    await turn('Thanks', 't3')                                    # no longer owed
    on_the_host(brain_client, scenario())
    (first, _), (second_start, second_end), (third, _) = bodies
    # status line (no purpose card wait); from p12 on, the platform's facts block
    assert 'Platform facts' in first and 'Phase: Design, open: no design yet.' in first
    assert 'Passed: Understand, Learn.' in second_start and 'Passed: Understand, Learn.' in third
    # Notes are optional, so a passed phase never injects a lessons nudge (no order by condition)
    for body in (first, second_start, second_end, third):
        assert 'Lessons review nudge' not in body and 'update_lessons once' not in body


def test_the_status_line_carries_the_purpose_confirmation_and_the_build_choices_the_client_stored(
        brain_api_db, brain_client, tmp_path):
    """P5 (live a-acme p11-r2): the client's confirmation and Composition choice reach the designer as facts on the next
    turn, read from where they are stored (the purpose ledger; status.json build_profile / build_audience), each with its
    revision. Before any choice the line says the defaults are nobody's choice."""
    import hashlib
    from agentogami.hosts.product import principal_binding
    from tests.hosts.test_brain_connection_services import on_the_host
    with_designer_tool(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'designer-workspaces-p5')
    owner = _who(settings.client_id)
    wid = products.create(owner)
    store = products.owned(owner, wid)
    store.write_file(wid, 'needs/user-needs.md', f'- [S1] {WORDS}\n', authority='brain')
    model = CensusTransport('anthropic', [Text('One.'), Text('Two.')])
    bodies = []

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    async def turn(text, key):
                        started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(), json={'input': text, 'request_key': key})
                        assert started.status_code == 202, started.text
                        before = len(model.requests)
                        [lease] = await kernel.runtime._claim_for_worker('phases', 1)
                        await kernel.runtime.execute(lease)
                        bodies.append(model.requests[before].body.decode('utf-8'))
                    await turn('Hello', 'p5-1')
                    ref = 'sha256:' + hashlib.sha256(WORDS.encode()).hexdigest()
                    assert (await api.post(f'/api/workspaces/{wid}/purpose', headers=_headers(),
                        json={'subject_ref': ref, 'request_id': 'p5'})).status_code == 200
                    store.set_build_profile(wid, expected_revision=0, profile='act', principal=principal_binding(owner))
                    store.set_build_audience(wid, expected_revision=0, audience='customer', principal=principal_binding(owner))
                    await turn('Done, I chose it', 'p5-2')
    on_the_host(brain_client, scenario())
    first, second = bodies
    assert 'Purpose confirmed by the client.' not in first
    assert ('Build choices: profile assist (the default, not chosen by the client); '
            'audience customer (the default, not chosen by the client).') in first
    assert 'Purpose confirmed by the client.' in second
    assert ('Build choices: profile act (chosen by the client, revision 1); '
            'audience customer (chosen by the client, revision 1).') in second


def test_t0537d_the_first_draft_lands_through_the_real_composer_with_search_only(brain_api_db, brain_client, tmp_path):
    """J20 on the real host: set_purpose + add_knowledge is accepted by the deployment's own Composer.validate (the unit
    test of the ops alone ran without validation and missed 's knowledge-audience rule)."""
    from brain import designer_ops as ops
    from tests.hosts.test_brain_connection_services import on_the_host
    with_designer_tool(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, 'dev')
    products = ProductServices(tmp_path / 'designer-workspaces-4')
    wid = products.create(_who(settings.client_id))
    batch = ops.first_draft_batch(WORDS, index='client-knowledge', source='https://cafe.example/menu')
    model = CensusTransport('anthropic', [ToolCall('record_needs', {'statements': WORDS}),
        ToolCall('propose_agent_ops', batch.model_dump(mode='json')), Text('Drafted.')])

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                await seed_source(kernel, wid, 'https://cafe.example/menu')   # The page the brain read first
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as api:
                    started = await api.post(f'/api/sessions/brain:{wid}/runs', headers=_headers(),
                        json={'input': f'{WORDS}. Please design it.', 'request_key': 'first-draft'})
                    assert started.status_code == 202, started.text
                    [lease] = await kernel.runtime._claim_for_worker('first-draft', 1)
                    await kernel.runtime.execute(lease)
    on_the_host(brain_client, scenario())
    results = [block['content'][0]['text'] for message in json.loads(model.requests[-1].body)['messages']
               for block in message.get('content', []) if isinstance(block, dict) and block.get('type') == 'tool_result']
    answer = json.loads(results[1])
    assert answer['ok'] is True and answer['validated'] is True, answer
    state = ops.loads(products.owned(_who(settings.client_id), wid).read_file(wid, ops.DRAFT_PATH))
    menu = selected_source_id({'kind': 'pages', 'workspace_id': wid}, 'https://cafe.example/menu')
    # R7b: one small page is `basic` (at most 3 documents and 150,000 characters), set by the host, never by the brain
    assert state.spec['capabilities'] == {'retrieval': {'index': 'client-knowledge', 'sources': [menu], 'tools': 'basic'}}
    assert state.knowledge_names == {menu: 'https://cafe.example/menu'}
    assert state.spec['models']['embedding']['model'] == client.spec.models['embedding'].model
    assert state.failed_cycles == 0 and state.purpose_at is not None


def test_round_17c_a_new_draft_of_a_built_agent_starts_from_at_most_8192_whatever_the_brain_asks():
    """The brain's own role asks for 32,000 (round 17); `designer_hooks` must not hand that to every agent it builds ((a))."""
    from types import SimpleNamespace
    from agentogami.hosts.brain_designer_tools import DESIGN_DEFAULT_MAX_OUTPUT_TOKENS, designer_hooks
    from brain.kernel import brain_agentspec
    spec = brain_agentspec()
    client = SimpleNamespace(spec=spec, deploy=None)
    build = SimpleNamespace(routes=SimpleNamespace(), client=client)
    _defaults, _validate, base = designer_hooks(build)
    assert base[1] == DESIGN_DEFAULT_MAX_OUTPUT_TOKENS == 8192 and spec.models["main"].max_output_tokens == 32_000


def test_round_17e_every_place_a_built_agent_starts_from_the_brains_model_caps_its_limit_at_8192():
    """The suite's four reds after round 17: the BuildSpec compile (`buildspec_destination`), its validation and the draft check read the
    brain's `main` limit (32,000 since round 17) for the agent they build, so every built agent inherited it: its case runs' bound (input
    plus 32,000 at the output price) no longer let the allowance admit the second request beside a cut stream's hold (P42, ADMITTED = 2),
    and a sonnet row of 8,192 refused it (`max-output`). One helper (`built_agent_base.base_model`) now serves them."""
    import inspect
    from brain import draft_check
    from agentogami.hosts import buildspec_destination, buildspec_validation
    from agentogami.hosts.built_agent_base import DESIGN_DEFAULT_MAX_OUTPUT_TOKENS, base_model, default_compile_meta
    from brain.kernel import brain_agentspec
    spec = brain_agentspec()
    assert spec.models['main'].max_output_tokens == 32_000
    assert base_model(spec) == (spec.models['main'].model, 8192) and DESIGN_DEFAULT_MAX_OUTPUT_TOKENS == 8192
    assert draft_check.BUILT_AGENT_MAX_OUTPUT_TOKENS == DESIGN_DEFAULT_MAX_OUTPUT_TOKENS
    from types import SimpleNamespace
    meta = draft_check.draft_meta(SimpleNamespace(spec=spec))
    assert meta.max_output_tokens == 8192
    # RF-02 moved the `base_model(` call out of the two compile sites into `built_agent_base.default_compile_meta`, which both now call
    # (the text compile's `_manifest`, the check of a BuildSpec text); the guarantee is unchanged, so the pointer moved with it (RF-02b)
    assert 'base_model(client_spec)' in inspect.getsource(default_compile_meta)
    assert 'max_output_tokens=max_output' in inspect.getsource(default_compile_meta)
    for module in (buildspec_destination, buildspec_validation):
        source = inspect.getsource(module)
        assert 'default_compile_meta(' in source and 'max_output_tokens=main.max_output_tokens' not in source
        # no site builds its own meta from the brain's role: a `CompileMeta(` call here would skip the cap
        assert 'CompileMeta(' not in source, module.__name__


def test_rf_02b_every_compile_site_gives_the_built_agent_at_most_8192_and_its_summarizer_follows_the_capped_model():
    """The behaviour behind the source ratchet above, through each compile site after RF-02 (text build, typed draft).

    The main role is at most 8,192 whether the agent compacts (a new design), has none (an unchanged older one) or keeps its committed
    role. The `summarizer` role is on the agent's own (capped) model and asks for the (3) ceiling of 10,000, which is above the
    main role's 8,192 on purpose: REFERENCE-PARAMETERS ("built agent summarizer", OBSERVED) gives the summarizer that ceiling "capped
    by the model row", and the gateway caps the request to the row (validation._uses), as it does the brain's own 32,000. It is a
    one-shot summary call, not a case run's reply, so it does not enter the run bound that P42 measures."""
    from types import SimpleNamespace
    from agentogami.buildspec_compile import to_agentspec
    from agentogami.buildspec_schema import load_archetype
    from agentogami.contracts import ModelRoleSpec
    from agentogami.hosts.buildspec_destination import compile_typed_draft
    from agentogami.hosts.built_agent_base import (SUMMARIZER_MAX_OUTPUT_TOKENS, compaction_for, default_compile_meta,
                                                 summarizer_role)
    from brain.kernel import brain_agentspec
    spec = brain_agentspec()
    assert spec.models['main'].max_output_tokens == 32_000 and SUMMARIZER_MAX_OUTPUT_TOKENS == 10_000
    main = ModelRoleSpec(model=spec.models['main'].model, max_output_tokens=8192)
    committed_role = ModelRoleSpec(model=main.model, max_output_tokens=3000)
    committed = {'source_hash': 'sha256:a', 'spec': {'models': {'summarizer': committed_role.model_dump(mode='json')}}}
    expected = {True: summarizer_role(main), False: None, 'committed': committed_role}
    asks = {True: True, False: False, 'committed': compaction_for(committed, 'sha256:a')}
    assert asks['committed'] == committed_role and compaction_for(committed, 'sha256:b') is True
    for case, compaction in asks.items():
        meta = default_compile_meta(spec, name='agent', version='v1', compaction=compaction)
        compiled, _ = to_agentspec(load_archetype('browser'), meta)
        assert compiled.models['main'] == main, case
        assert compiled.models.get('summarizer') == expected[case], case
    # the typed draft: the designer's start is capped (17c); the build adds the summarizer on that capped model
    class Store:
        def build_profile(self, wid): return {'profile': 'assist', 'revision': 0, 'actor': None}
        def build_audience(self, wid): return {'audience': 'customer', 'revision': 0, 'actor': None}
    raw = spec.model_dump(mode='json')
    raw['models'] = {'main': main.model_dump(mode='json')}
    built, *_ = compile_typed_draft(Store(), 'ws_' + 'a' * 12, SimpleNamespace(spec=raw, spec_hash='ab' * 32, evidence=None), spec,
                                    compaction=True)
    assert built.models['main'] == main and built.models['summarizer'] == summarizer_role(main)
