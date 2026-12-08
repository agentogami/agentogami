"""04.54 / design 8.3: exact GitHub PR reconciliation evidence.

This adapter is not a tool registration or permission boundary. It provides no
write API. Host activation must independently prove PR-only effective authority.
"""
from dataclasses import asdict, dataclass
import json
import re

from agentogami.contracts import LookupFound, LookupIndeterminate, OutcomeKind


async def operator_observation_matches(http, record, *, timeout_s):
    """Recheck visible facts of host-validated operator evidence; grants no authority.

    Hidden token grants/bypass memberships remain explicitly operator-attested.
    Never replace an observed mismatch with that attestation. This reads only
    fixed GitHub routes and cannot make a remote policy change atomic with I/O.
    """
    async def read(path, *, params=None):
        result = await http.send('GET', path, timeout_s=timeout_s, params=params)
        return result.body if result.kind is OutcomeKind.SUCCESS and result.status == 200 else None
    actor = await read('/user')
    if (not isinstance(actor, dict) or type(actor.get('id')) is not int
            or actor['id'] != record.actor_id or actor.get('type') != 'User'):
        return False
    prefix = '/repos/' + record.repository
    repo = await read(prefix)
    if (not isinstance(repo, dict) or type(repo.get('id')) is not int or repo['id'] != record.repository_id
            or repo.get('full_name') != record.repository or repo.get('default_branch') != 'main'
            or not isinstance(repo.get('permissions'), dict) or repo['permissions'].get('admin') is not False):
        return False
    active = await read(prefix + '/rules/branches/main', params={'per_page': '100'})
    expected = record.main_policy
    if (not isinstance(active, list) or len(active) >= 100 or not any(
            _blocks_update(rule) and type(rule.get('ruleset_id')) is int
            and rule['ruleset_id'] == expected['id'] and rule.get('ruleset_source_type') == 'Repository'
            and rule.get('ruleset_source') == record.repository for rule in active)):
        return False
    observed = await read(prefix + '/rulesets/' + str(expected['id']))
    if not isinstance(observed, dict):
        return False
    def canonical(value):
        return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)
    # The endpoint can hide bypass_actors. Every other captured field must remain
    # visible and exact; visible bypass data must agree with the operator record.
    for key, value in expected.items():
        if key == 'bypass_actors' and key not in observed:
            continue
        if key not in observed or canonical(observed[key]) != canonical(value):
            return False
    latest = await read(prefix + '/rules/branches/main', params={'per_page': '100'})
    return canonical(latest) == canonical(active)


async def main_update_blocked(http, *, repository, actor_id, timeout_s):
    """Observe a narrow provider policy, not token provisioning or authorization.

    The host must separately bind the authenticated numeric user to a current,
    single-repository fine-grained credential. This probe grants no permission.
    GitHub may omit bypass_actors: an omitted list is never an empty list.
    See https://docs.github.com/en/rest/repos/rules#get-a-repository-ruleset.
    Only explicit user bypasses are supported; roles/teams need more evidence.
    """
    if (not isinstance(repository, str)
            or not re.fullmatch(r'[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+', repository)
            or repository.split('/')[1] in {'.', '..'}
            or type(actor_id) is not int or actor_id <= 0):
        return False
    path = f'/repos/{repository}/rules/branches/main'
    async def read(path):
        response = await http.send('GET', path, timeout_s=timeout_s, params={'per_page': '100'})
        return response.body if response.kind is OutcomeKind.SUCCESS and response.status == 200 else None
    active = await read(path)
    if not isinstance(active, list) or len(active) >= 100:
        return False
    for rule in active:
        if (not isinstance(rule, dict) or rule.get('type') != 'update'
                or rule.get('ruleset_source_type') != 'Repository'
                or rule.get('ruleset_source') != repository
                or type(rule.get('ruleset_id')) is not int or rule['ruleset_id'] <= 0):
            continue
        policy = await read(f'/repos/{repository}/rulesets/{rule["ruleset_id"]}')
        if not isinstance(policy, dict):
            continue
        if (policy.get('id') != rule['ruleset_id'] or policy.get('target') != 'branch'
                or policy.get('source_type') != 'Repository' or policy.get('source') != repository
                or policy.get('enforcement') != 'active'
                or policy.get('conditions') != {'ref_name': {'include': ['refs/heads/main'], 'exclude': []}}):
            continue
        bypass = policy.get('bypass_actors')
        if (not isinstance(bypass, list) or any(not isinstance(actor, dict)
                or actor.get('actor_type') != 'User' or type(actor.get('actor_id')) is not int
                or actor['actor_id'] <= 0 or actor['actor_id'] == actor_id
                or actor.get('bypass_mode') not in {'always', 'pull_request', 'exempt'} for actor in bypass)):
            continue
        if (not _blocks_update(rule) or not isinstance(policy.get('rules'), list)
                or not any(_blocks_update(item) for item in policy['rules'])):
            continue
        # An observation is not a remote lock: repeat before every write and
        # retain unknown if protection changes during an already-sent request.
        return await read(path) == active
    return False


def _blocks_update(rule):
    return (isinstance(rule, dict) and rule.get('type') == 'update'
        and isinstance(rule.get('parameters'), dict)
        and rule['parameters'].get('update_allows_fetch_and_merge') is False)


@dataclass(frozen=True)
class PrTarget:
    repository: str
    branch: str
    base_branch: str
    base: str
    head: str
    tree: str

    def __post_init__(self):
        if (not isinstance(self.repository,str)
                or not re.fullmatch(r'[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+',self.repository)
                or self.repository.split('/')[1] in {'.','..'}
                or not isinstance(self.branch,str)
                or not re.fullmatch(r'brain/[A-Za-z0-9_-]+/[A-Za-z0-9_-]+',self.branch)
                or not isinstance(self.base_branch,str)
                or not all(re.fullmatch(r'[A-Za-z0-9_-][A-Za-z0-9_.-]*',part)
                    and '..' not in part and not part.endswith(('.', '.lock'))
                    for part in self.base_branch.split('/'))
                or not all(isinstance(sha,str) and re.fullmatch('[0-9a-f]{40}',sha)
                    for sha in (self.base,self.head,self.tree))):
            raise ValueError('PR target requires exact repository, operation branch and Git object IDs')


class GitHubPrLookup:
    def __init__(self, http, *, timeout_s):
        self.http, self.timeout_s = http, timeout_s

    async def before_create(self, target):
        """A phase check: exact existing receipt, True for clear PR creation,
        or False for conflicting/unreadable evidence. True is NEVER whole
        operation absence: the branch and Git objects already exist.

        Adapt Hermes review_pr_list before review_create_pr. Observe immutable
        commit/tree/sole parent and both current refs around PR reads. These
        observations cannot lock out a hostile remote administrator.
        """
        prefix = '/repos/' + target.repository
        async def read(path, *, params=None):
            result = await self.http.send('GET', prefix + path, timeout_s=self.timeout_s, params=params)
            return result.body if result.kind is OutcomeKind.SUCCESS and result.status == 200 else None
        async def base_matches():
            base = await read('/git/ref/heads/' + target.base_branch)
            return (isinstance(base, dict) and base.get('ref') == 'refs/heads/' + target.base_branch
                and isinstance(base.get('object'), dict) and base['object'].get('type') == 'commit'
                and base['object'].get('sha') == target.base)
        async def current_target():
            if not await base_matches() or not await self._branch_matches(target):
                return False
            commit = await read('/git/commits/' + target.head)
            immutable = (isinstance(commit, dict) and commit.get('sha') == target.head
                and isinstance(commit.get('tree'), dict) and commit['tree'].get('sha') == target.tree
                and isinstance(commit.get('parents'), list) and len(commit['parents']) == 1
                and isinstance(commit['parents'][0], dict) and commit['parents'][0].get('sha') == target.base)
            return immutable and await self._branch_matches(target) and await base_matches()
        if not await current_target():
            return False
        params = {'head': target.repository.split('/')[0] + ':' + target.branch, 'state': 'all', 'per_page': '100'}
        observed = await read('/pulls', params=params)
        if not isinstance(observed, list) or len(observed) > 1:
            return False
        if observed:
            found = await self.lookup(target)
            return found if isinstance(found, LookupFound) and await current_target() else False
        # Repeat the mutable absence and refs, without retrying any failed read.
        return await read('/pulls', params=params) == [] and await current_target()

    async def lookup(self, target):
        # Ported from hermes-agent@0a374d167424cdc730ce9761368b62255b551e58
        # hermes_cli/web_git.py:review_pr_list/_own_pr, with changes: REST exact
        # owner:branch selection (opencode github.handler.ts:createPR), fail closed.
        response = await self.http.send('GET', f'/repos/{target.repository}/pulls',
            timeout_s=self.timeout_s, params={'head':target.repository.split('/')[0]+':'+target.branch,
                'state':'all','per_page':'100'})
        unknown = LookupIndeterminate(reason='PR lookup did not prove the exact outcome')
        if (response.kind is not OutcomeKind.SUCCESS or response.status!=200
                or not isinstance(response.body,list) or len(response.body)!=1):
            return unknown
        pr = response.body[0]
        if not _matches_pr(pr,target):
            return unknown
        if not await self._branch_matches(target):
            return unknown
        commit = await self.http.send('GET', f'/repos/{target.repository}/git/commits/{target.head}',
                                      timeout_s=self.timeout_s)
        if commit.kind is not OutcomeKind.SUCCESS or commit.status!=200 or not isinstance(commit.body,dict):
            return unknown
        obj = commit.body
        parents = obj.get('parents')
        if (obj.get('sha')!=target.head or not isinstance(obj.get('tree'),dict)
                or obj['tree'].get('sha')!=target.tree or not isinstance(parents,list) or len(parents)!=1
                or not isinstance(parents[0],dict) or parents[0].get('sha')!=target.base):
            return unknown
        # Reobserve mutable references after immutable object I/O. These reads
        # are evidence checks, not a retry of a failed request. GitHub does not
        # supply a transaction over these resources; this is observation, not a
        # lease that prevents remote edits after the final response.
        latest = await self.http.send('GET',f'/repos/{target.repository}/pulls/{pr["number"]}',
                                      timeout_s=self.timeout_s)
        if (latest.kind is not OutcomeKind.SUCCESS or latest.status!=200
                or not _matches_pr(latest.body,target) or latest.body['number']!=pr['number']
                or not await self._branch_matches(target)):
            return unknown
        return LookupFound(receipt={**asdict(target),'number':pr['number']})

    async def _branch_matches(self,target):
        branch = await self.http.send('GET',f'/repos/{target.repository}/git/ref/heads/{target.branch}',
                                      timeout_s=self.timeout_s)
        return (branch.kind is OutcomeKind.SUCCESS and branch.status==200 and isinstance(branch.body,dict)
                and branch.body.get('ref')=='refs/heads/'+target.branch
                and isinstance(branch.body.get('object'),dict)
                and branch.body['object'].get('type')=='commit' and branch.body['object'].get('sha')==target.head)


def _matches_pr(pr,target):
    if (not isinstance(pr,dict) or type(pr.get('number')) is not int or pr['number']<=0
            or pr.get('state')!='open' or 'merged_at' not in pr or pr['merged_at'] is not None):
        return False
    for name,ref,sha in (('head',target.branch,target.head),('base',target.base_branch,target.base)):
        side = pr.get(name)
        if (not isinstance(side,dict) or side.get('ref')!=ref or side.get('sha')!=sha
                or not isinstance(side.get('repo'),dict)
                or side['repo'].get('full_name')!=target.repository):
            return False
    return True
