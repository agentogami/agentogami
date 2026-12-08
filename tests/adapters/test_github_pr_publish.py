"""04.54 publication requests: exact immutable payloads and fixed endpoints."""
import importlib.util


def test_pr_requests_allow_only_exact_git_object_ref_and_pull_creation():
    assert importlib.util.find_spec('agentogami.adapters.github_pr_publish'), 'PR requires a fixed publication request plan'
    from agentogami.adapters.github_pr import PrTarget
    from agentogami.adapters.github_pr_plan import plan_tree, plan_commit
    from agentogami.adapters.github_pr_publish import publication_steps
    tree = plan_tree({'sha': '4b825dc642cb6eb9a060e54bf8d69288fbee4904', 'truncated': False, 'tree': []},
        {'report.txt': b'new\n'}, ())
    commit = plan_commit(tree.tree, parent='a'*40, name='Approved Author', email='author@example.test',
        timestamp=1700000000, message='Agentogami task/op\n')
    target = PrTarget('owner/project', 'brain/task/op', 'main', 'a'*40, commit.sha, tree.tree)
    steps = publication_steps(target, tree, commit, title='Report', body='Reviewed report')
    assert [(step.key, step.path) for step in steps] == [
        ('blob:3e757656cf36eca53338e520d134963a44f793f8', '/repos/owner/project/git/blobs'),
        ('tree', '/repos/owner/project/git/trees'), ('commit', '/repos/owner/project/git/commits'),
        ('branch', '/repos/owner/project/git/refs'), ('pr', '/repos/owner/project/pulls')]
    assert all(step.method == 'POST' for step in steps)
    assert steps[-2].body == {'ref': 'refs/heads/brain/task/op', 'sha': commit.sha}
    assert steps[-1].body == {'head': 'brain/task/op', 'base': 'main', 'title': 'Report',
        'body': 'Reviewed report', 'maintainer_can_modify': False}
    mutated = steps[-1].body
    mutated['head'] = 'main'
    assert steps[-1].body['head'] == 'brain/task/op'
