"""04.97: prove the two private scratch INSERTs without granting host DML."""
import ast
from pathlib import Path

import pytest
import single_writer_scan as scan
from agentogami.kernel.state.writers import WRITERS


SOURCE = Path(__file__).resolve().parents[3] / 'agentogami/hosts/test_world_knowledge.py'


def _plant(root, source, name='test_world_knowledge.py'):
    (root / 'agentogami/kernel').mkdir(parents=True)
    path = root / 'agentogami/hosts' / name
    path.parent.mkdir(parents=True)
    path.write_text(source, encoding='utf-8', newline='')


def test_scratch_knowledge_writer_scan_proves_only_the_guarded_clone_inserts(tmp_path):
    _plant(tmp_path, SOURCE.read_text(encoding='utf-8'))
    assert len(scan.find_writes(tmp_path, WRITERS)) == 2
    assert scan.scan_single_writer(tmp_path, WRITERS) == []


def test_scratch_knowledge_writer_scan_accepts_format_and_comment_changes(tmp_path):
    source = ast.unparse(ast.parse(SOURCE.read_text(encoding='utf-8')))
    _plant(tmp_path, '# Reformatting does not change the audited producer.\n\n' + source + '\n')
    assert len(scan.find_writes(tmp_path, WRITERS)) == 2
    assert scan.scan_single_writer(tmp_path, WRITERS) == []


@pytest.mark.parametrize('before,after', [
    ('schema=target_schema,', "schema='cap_knowledge',"),
    ('schema=target_schema,', 'schema=other_schema,'),
    ("if not re.fullmatch(r'quality_[0-9a-f]{32}', target_schema):", 'if False:'),
    ("r'quality_[0-9a-f]{32}'", "r'.*'"),
    ("raise ValueError('invalid_world_knowledge')\n    refs =", 'pass\n    refs ='),
    ('    refs = validate_refs(refs)', "    target_schema = 'cap_knowledge'\n    refs = validate_refs(refs)"),
    ('import re', 'import untrusted as re'),
    ('from sqlalchemy import MetaData, func, insert, select',
        'from sqlalchemy import func, insert, select\nfrom untrusted import MetaData'),
    ('from agentogami.capabilities.knowledge.store import', 'from untrusted import'),
    ("insert(translated['indexes'])", 'insert(indexes)'),
    ("    for index in sorted(selected_indexes):", "    translated['indexes'] = indexes\n    for index in sorted(selected_indexes):"),
    ('    metadata, translated = MetaData(), {}', '    re.fullmatch = lambda *args: True\n    metadata, translated = MetaData(), {}'),
])
def test_scratch_knowledge_writer_scan_refuses_schema_guard_import_and_target_sabotage(tmp_path, before, after):
    source = SOURCE.read_text(encoding='utf-8')
    assert source.count(before) == 1
    _plant(tmp_path, source.replace(before, after))
    assert scan.scan_single_writer(tmp_path, WRITERS), 'unproven scratch target inherited writer authority'


def test_scratch_knowledge_writer_scan_cannot_be_borrowed_by_another_host(tmp_path):
    _plant(tmp_path, SOURCE.read_text(encoding='utf-8'), 'forged.py')
    assert len(scan.scan_single_writer(tmp_path, WRITERS)) == 2


@pytest.mark.parametrize('alias', ['import re as regex', 'regex = re'])
def test_scratch_knowledge_writer_scan_refuses_aliased_guard_mutation(tmp_path, alias):
    source = SOURCE.read_text(encoding='utf-8')
    _plant(tmp_path, source.replace('import re',
        'import re\n' + alias + '\nregex.fullmatch = lambda *args: True', 1))
    violations = scan.scan_single_writer(tmp_path, WRITERS)
    assert len(violations) == 2 and all(scan.OPAQUE in violation for violation in violations), violations


def test_scratch_knowledge_writer_scan_refuses_dynamic_guard_import(tmp_path):
    source = SOURCE.read_text(encoding='utf-8')
    _plant(tmp_path, source.replace('import re',
        "import re\nregex = __import__('re')\nregex.fullmatch = lambda *args: True", 1))
    violations = scan.scan_single_writer(tmp_path, WRITERS)
    assert len(violations) == 2 and all(scan.OPAQUE in violation for violation in violations), violations


def test_scratch_knowledge_writer_scan_refuses_destructured_table_mutation(tmp_path):
    source = SOURCE.read_text(encoding='utf-8')
    _plant(tmp_path, source.replace('    metadata, translated = MetaData(), {}',
        '    live, = (indexes,)\n    live.to_metadata = lambda *args, **kwargs: live\n'
        '    metadata, translated = MetaData(), {}', 1))
    violations = scan.scan_single_writer(tmp_path, WRITERS)
    assert len(violations) == 2 and all(scan.OPAQUE in violation for violation in violations), violations


@pytest.mark.parametrize('before,after', [
    ('if len(refs) > 100:', 'if False:'),
    ('return (table.c.client_id == scope.client_id, table.c.tenant_id == scope.tenant_id)', 'return ()'),
])
def test_scratch_knowledge_writer_scan_refuses_unaudited_helper_changes(tmp_path, before, after):
    source = SOURCE.read_text(encoding='utf-8')
    assert source.count(before) == 1
    _plant(tmp_path, source.replace(before, after))
    violations = scan.scan_single_writer(tmp_path, WRITERS)
    assert len(violations) == 2 and all(scan.OPAQUE in violation for violation in violations), violations


@pytest.mark.parametrize('extra,expected', [
    ("\nfrom sqlalchemy import Table\nlive = Table('indexes', MetaData(), schema='cap_knowledge')\ninsert(live)\n", 'cap_knowledge.indexes'),
    ('\nfrom sqlalchemy import text\ntext(untrusted_sql)\n', scan.OPAQUE),
])
def test_scratch_knowledge_writer_scan_still_reports_unrelated_production_and_opaque_writes(tmp_path, extra, expected):
    _plant(tmp_path, SOURCE.read_text(encoding='utf-8') + extra)
    violations = scan.scan_single_writer(tmp_path, WRITERS)
    assert len(violations) == 3 and expected in violations[-1], violations
    assert all(scan.OPAQUE in violation for violation in violations[:2]), violations
