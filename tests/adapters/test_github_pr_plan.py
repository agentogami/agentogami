"""04.54 immutable Git planning: working-copy absence is not deletion."""
import importlib.util
import pytest


def test_pr_plan_overlays_verified_files_without_deleting_untouched_base():
    assert importlib.util.find_spec('agentogami.adapters.github_pr_plan'), 'PR approval needs an immutable complete Git tree'
    from agentogami.adapters.github_pr_plan import plan_tree
    base = {'sha': '1549f14f4f6dfae9863ed2116e5edba258d7e6c5', 'truncated': False, 'tree': [
        {'path': 'keep.txt', 'mode': '100644', 'type': 'blob', 'sha': 'b'*40},
        {'path': 'change.txt', 'mode': '100644', 'type': 'blob', 'sha': 'c'*40},
        {'path': 'delete.txt', 'mode': '100644', 'type': 'blob', 'sha': 'd'*40}]}
    plan = plan_tree(base, {'change.txt': b'new\n'}, ('delete.txt',))
    assert [(e['path'], e['sha']) for e in plan.entries] == [
        ('change.txt', '3e757656cf36eca53338e520d134963a44f793f8'), ('keep.txt', 'b'*40)]
    assert plan.blobs == (('3e757656cf36eca53338e520d134963a44f793f8', b'new\n'),)
    assert len(plan.tree) == 40


def test_pr_plan_rejects_incomplete_base_even_when_provider_truncated_flag_is_false():
    from agentogami.adapters.github_pr_plan import plan_tree
    with pytest.raises(ValueError, match='base tree'):
        plan_tree({'sha': 'a'*40, 'truncated': False, 'tree': []}, {}, ())


def test_pr_plan_cannot_mutate_approved_tree_entries():
    from agentogami.adapters.github_pr_plan import plan_tree
    plan = plan_tree({'sha': '4b825dc642cb6eb9a060e54bf8d69288fbee4904', 'truncated': False, 'tree': []},
        {'a.txt': b'new\n'}, ())
    with pytest.raises(TypeError):
        plan.entries[0]['sha'] = 'f'*40


@pytest.mark.parametrize('before,after', [('a', 'a/b'), ('a/b', 'a')])
def test_pr_plan_refuses_file_directory_type_change_even_with_explicit_deletion(before, after):
    from agentogami.adapters.github_pr_plan import plan_tree
    original = plan_tree({'sha': '4b825dc642cb6eb9a060e54bf8d69288fbee4904',
        'truncated': False, 'tree': []}, {before: b'old'}, ())
    base = {'sha': original.tree, 'truncated': False, 'tree': [dict(e) for e in original.entries]}
    with pytest.raises(ValueError, match='replace'):
        plan_tree(base, {after: b'new'}, (before,))


@pytest.mark.parametrize('path', ['../a', '.git/config', '/a', 'a\\b', 'a\nb', 'x:y',
    'NUL.txt', 'a.', 'a /b', 'a\u200bb', 'e\u0301.txt', 'a?b', '~name'])
def test_pr_plan_refuses_unsafe_git_paths(path):
    from agentogami.adapters.github_pr_plan import plan_tree
    with pytest.raises(ValueError, match='path'):
        plan_tree({'sha': '4b825dc642cb6eb9a060e54bf8d69288fbee4904', 'truncated': False, 'tree': []},
            {path: b'x'}, ())


def test_pr_commit_plan_binds_exact_parent_tree_and_host_author():
    from agentogami.adapters import github_pr_plan
    build = getattr(github_pr_plan, 'plan_commit', None)
    assert build is not None, 'PR approval must bind a deterministic single-parent commit before publishing'
    tree = github_pr_plan.plan_tree({'sha': '4b825dc642cb6eb9a060e54bf8d69288fbee4904',
        'truncated': False, 'tree': []}, {'report.txt': b'new\n'}, ())
    value = build(tree.tree, parent='a'*40, name='Approved Author', email='author@example.test',
        timestamp=1700000000, message='Agentogami task/op\n')
    assert value.body['parents'] == ['a'*40]
    assert value.body['tree'] == tree.tree
    assert value.body['author'] == value.body['committer'] == {
        'name': 'Approved Author', 'email': 'author@example.test', 'date': '2023-11-14T22:13:20Z'}
    assert value.sha != build(tree.tree, parent='b'*40, name='Approved Author',
        email='author@example.test', timestamp=1700000000, message='Agentogami task/op\n').sha
