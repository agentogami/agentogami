"""04.54 / design 8.3: fixed GitHub publication requests, no I/O or authority.

Adapt Hermes review_create_pr's publish-before-PR order; the host journals each
request separately and never swallows failures or retries a possibly sent step.
"""
import base64
from dataclasses import dataclass
import json

from agentogami.adapters.github_pr import PrTarget
from agentogami.adapters.github_pr_plan import CommitPlan, TreePlan


@dataclass(frozen=True)
class PrStep:
    key: str
    path: str
    body_json: str
    expected: str

    @property
    def method(self):
        return 'POST'

    @property
    def body(self):
        return json.loads(self.body_json)


def publication_steps(target, tree, commit, *, title, body):
    if (type(target) is not PrTarget or type(tree) is not TreePlan or type(commit) is not CommitPlan
            or target.base_branch != 'main' or target.tree != tree.tree or target.head != commit.sha
            or commit.body.get('tree') != tree.tree or commit.body.get('parents') != [target.base]
            or not isinstance(title, str) or not title.strip() or not isinstance(body, str)
            or '\0' in title or '\0' in body):
        raise ValueError('PR publication differs from its immutable plan')
    prefix = f'/repos/{target.repository}/'
    def step(key, suffix, payload, expected):
        return PrStep(key, prefix + suffix,
            json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False), expected)
    # Ported from hermes-agent@0a374d167424cdc730ce9761368b62255b551e58
    # hermes_cli/web_git.py:review_create_pr (498-504), with changes: explicit
    # immutable REST objects, create-only ref, no ambient branch or hidden push.
    result = [step('blob:' + sha, 'git/blobs',
        {'content': base64.b64encode(data).decode('ascii'), 'encoding': 'base64'}, sha)
        for sha, data in sorted(dict(tree.blobs).items())]
    result += [step('tree', 'git/trees', {'tree': [dict(entry) for entry in tree.entries]}, target.tree),
        step('commit', 'git/commits', commit.body, target.head),
        step('branch', 'git/refs', {'ref': 'refs/heads/' + target.branch, 'sha': target.head}, target.head),
        step('pr', 'pulls', {'head': target.branch, 'base': target.base_branch,
            'title': title, 'body': body, 'maintainer_can_modify': False}, target.branch)]
    return tuple(result)
