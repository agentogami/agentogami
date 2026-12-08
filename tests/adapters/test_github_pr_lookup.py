"""04.54 adapter evidence only; native approval/restart acceptance is separate."""
import httpx
import pytest
from dataclasses import replace

from agentogami.adapters.github_pr import GitHubPrLookup, PrTarget
from agentogami.adapters.http.connector import DestinationContract, HttpConnector
from agentogami.contracts import LookupFound, LookupIndeterminate
from agentogami.testing.db import run_async


TARGET = PrTarget(repository='owner/project', branch='brain/task/op', base_branch='main',
                  base='a'*40, head='b'*40, tree='c'*40)


def responses():
    repo = {'full_name': 'owner/project'}
    return {
        '/repos/owner/project/git/ref/heads/brain/task/op': {
            'ref': 'refs/heads/brain/task/op', 'object': {'type': 'commit', 'sha': 'b'*40}},
        '/repos/owner/project/git/commits/'+'b'*40: {
            'sha': 'b'*40, 'tree': {'sha': 'c'*40}, 'parents': [{'sha': 'a'*40}]},
        '/repos/owner/project/pulls': [{'number': 7, 'state': 'open', 'merged_at': None,
            'head': {'ref': 'brain/task/op', 'sha': 'b'*40, 'repo': repo},
            'base': {'ref': 'main', 'sha': 'a'*40, 'repo': repo}}],
    }


async def lookup(payloads, *, during_commit=None, creating=False):
    calls = []
    def handle(request):
        calls.append(request)
        assert request.method == 'GET'
        assert request.url.host == 'api.github.com'
        if '/git/commits/' in request.url.path and during_commit is not None:
            during_commit(payloads)
        body = (payloads['/repos/owner/project/pulls'][0] if request.url.path.endswith('/pulls/7')
                else payloads[request.url.path])
        if isinstance(body,Exception): raise body
        return body if isinstance(body,httpx.Response) else httpx.Response(200, json=body)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        http = HttpConnector(client, DestinationContract(scheme='https', host='api.github.com',
                                                       idempotency_header=None), env='test')
        adapter = GitHubPrLookup(http, timeout_s=5)
        return await (adapter.before_create(TARGET) if creating else adapter.lookup(TARGET)), calls


@pytest.mark.parametrize('ref', ['main', 'brain/task/op'])
def test_pr_creation_reobserves_refs_after_final_commit_read(ref):
    payloads = responses()
    payloads['/repos/owner/project/pulls'] = []
    payloads['/repos/owner/project/git/ref/heads/main'] = {
        'ref': 'refs/heads/main', 'object': {'type': 'commit', 'sha': TARGET.base}}
    reads = []
    def move_after_last_commit_read(values):
        reads.append('commit')
        if len(reads) == 2:
            values['/repos/owner/project/git/ref/heads/' + ref]['object']['sha'] = 'd'*40
    result, calls = run_async(lookup(payloads, during_commit=move_after_last_commit_read, creating=True))
    assert reads == ['commit', 'commit']
    assert result is False, 'a ref moved during final object I/O cannot permit PR creation'
    assert all(request.method == 'GET' for request in calls)


def test_pr_lookup_proves_exact_own_repo_branch_commit_and_parent():
    result, calls = run_async(lookup(responses()))
    assert isinstance(result, LookupFound), 'exact branch/commit/PR must recover the lost acknowledgement'
    assert dict(result.receipt) == {'repository': 'owner/project', 'branch': 'brain/task/op',
        'base_branch': 'main', 'base': 'a'*40, 'head': 'b'*40, 'tree': 'c'*40, 'number': 7}
    pull = next(r for r in calls if r.url.path.endswith('/pulls'))
    assert dict(pull.url.params) == {'head': 'owner:brain/task/op', 'state': 'all', 'per_page': '100'}


@pytest.mark.parametrize('path,value', [
    (('head','repo','full_name'),'stranger/project'),
    (('base','repo','full_name'),'owner/other'),
    (('head','ref'),'brain/other/op'),
    (('head','sha'),'d'*40),
    (('base','ref'),'other'),
    (('base','sha'),'d'*40),
    (('state',),'closed'),
    (('merged_at',),'2026-10-15T00:00:00Z'),
    (('head','repo'),None),
])
def test_pr_lookup_refuses_foreign_or_changed_pull_request(path,value):
    payloads = responses()
    obj = payloads['/repos/owner/project/pulls'][0]
    for key in path[:-1]: obj = obj[key]
    obj[path[-1]] = value
    result, _ = run_async(lookup(payloads))
    assert isinstance(result,LookupIndeterminate), 'changed/foreign PR must not certify the approved operation'


@pytest.mark.parametrize('kind,field,value', [
    ('branch','ref','refs/heads/other'),
    ('branch','object',{'type':'tag','sha':'b'*40}),
    ('branch','object',{'type':'commit','sha':'d'*40}),
    ('commit','sha','d'*40),
    ('commit','tree',{'sha':'d'*40}),
    ('commit','parents',[{'sha':'d'*40}]),
    ('commit','parents',[{'sha':'a'*40},{'sha':'d'*40}]),
])
def test_pr_lookup_refuses_unverified_branch_tree_or_parent(kind,field,value):
    payloads = responses()
    key = '/repos/owner/project/git/' + ('ref/heads/brain/task/op' if kind=='branch' else 'commits/'+'b'*40)
    payloads[key][field] = value
    result, _ = run_async(lookup(payloads))
    assert isinstance(result,LookupIndeterminate), 'branch and single-parent commit must match verified identity'


@pytest.mark.parametrize('field,value', [
    ('repository','owner/project/../other'),('repository','owner/project?secret=x'),
    ('branch','main'),('branch','brain/task/../op'),('branch','brain/task/op?x=y'),
    ('base_branch','main\n'),('base','a'*39),('head','x'*40),('tree','c'*40+'\n'),
])
def test_pr_lookup_target_rejects_path_and_identity_injection(field,value):
    with pytest.raises(ValueError,match='PR target'):
        replace(TARGET,**{field:value})


@pytest.mark.parametrize('change', ['branch','pull'])
def test_pr_lookup_rechecks_mutable_refs_after_commit_io(change):
    def mutate(payloads):
        if change=='branch':
            payloads['/repos/owner/project/git/ref/heads/brain/task/op']['object']['sha']='d'*40
        else:
            payloads['/repos/owner/project/pulls'][0]['base']['sha']='d'*40
    result, _ = run_async(lookup(responses(),during_commit=mutate))
    assert isinstance(result,LookupIndeterminate), 'changed refs during lookup cannot certify the PR'


@pytest.mark.parametrize('body', [[],None,{},[None],[{'number':True}],
    httpx.Response(403,json={'message':'private-detail'}),
    httpx.Response(302,headers={'location':'https://stranger.invalid/'}),
    httpx.ReadTimeout('private-detail')])
def test_pr_lookup_never_claims_final_absence_or_retries_ambiguous_lookup(body):
    payloads = responses()
    payloads['/repos/owner/project/pulls'] = body
    result, calls = run_async(lookup(payloads))
    assert isinstance(result,LookupIndeterminate)
    assert 'private-detail' not in result.reason
    assert len(calls)==1, 'failed lookup has no hidden retry'


@pytest.mark.parametrize('count',[2,100])
def test_pr_lookup_refuses_duplicate_or_full_result_pages(count):
    payloads = responses()
    payloads['/repos/owner/project/pulls'] *= count
    result, calls = run_async(lookup(payloads))
    assert isinstance(result,LookupIndeterminate)
    assert len(calls)==1
