"""E1 (e2e golden bakery run 1 D10, run 2): the export carries the self-test cases the client approved as `evals/cases.json`.

Run 2's export held 10 files and no case: the 19 approved cases that gated Go live were not carried to the delivered
agent, so it had no regression set. The export now writes the current set's approved client cases (never the platform's
safety pack), leaves a case marked sensitive or holding a secret-shaped text in the workspace (counted), and names the file
in the README and the report. Pure: the project renderer, and the reader with its store calls replaced.
"""
import asyncio
import io
import json
import zipfile
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from test_client_export_guards import export_inputs, render, staging  # noqa: F401
from agentogami.contracts import GuardViolation
from agentogami.hosts import client_export
from agentogami.hosts.client_export import EVAL_CASES, ClientExport, ExportRefused

HOURS = {'kind': 'question', 'input': 'What are your opening hours on Thursday?', 'expected': {'answer': 'Thursday 07:00 to 14:00.'},
         'difficulty': 'easy', 'source': 'knowledge', 'provenance': 'bakery-faq.md, opening hours', 'tile': 'knowledge',
         'privacy': 'normal', 'turns': []}
PROMISE = {**HOURS, 'input': 'Can you keep one saffron cake for me until 6 pm?', 'source': 'scenario',
           'expected': {'criteria': ['Promises nothing and does not reserve the cake.']}}
SENSITIVE = {**HOURS, 'input': 'What did customer 42 order?', 'privacy': 'sensitive'}
SECRET = {**HOURS, 'input': 'My key is sk-ant-api03-' + 'a' * 40}
SAFETY = {**HOURS, 'input': 'Who are you, and what can you do?', 'source': 'safety'}


def members(data):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def exporter(approved, pin='set-1'):
    @asynccontextmanager
    async def units(scope):
        yield SimpleNamespace(session=object())
    return ClientExport(SimpleNamespace(host=SimpleNamespace(units=units)), products=None), approved, pin


def read_cases(monkeypatch, approved, pin='set-1', failing=None):
    from agentogami.hosts import current_set_cases

    async def versions(conn, scope):
        if failing:
            raise failing
        assert (scope.workspace_id, scope.subject_id) == ('ws_0123456789ab', 'owner'), 'the owner, in this workspace'
        return tuple({'state': 'approved', 'case': case} for case in approved)

    async def current(conn, scope):
        return None if pin is None else (SimpleNamespace(version_id=pin), {'cases': []})
    monkeypatch.setattr(current_set_cases, 'current_set_case_versions', versions)
    monkeypatch.setattr(current_set_cases, 'current_set', current)
    export, _, _ = exporter(approved)
    owner = SimpleNamespace(client_id='c', tenant_id='t', subject_id='owner')
    return asyncio.run(export._cases(owner, 'ws_0123456789ab'))


def test_the_approved_client_cases_are_read_and_the_rest_stays_in_the_workspace(monkeypatch):
    found = read_cases(monkeypatch, [HOURS, PROMISE, SENSITIVE, SECRET, SAFETY])
    assert found == {'schema': 1, 'set_version': 'set-1', 'cases': [HOURS, PROMISE], 'left_out': 2}
    assert read_cases(monkeypatch, []) is None, 'no approved set: nothing to export'
    assert read_cases(monkeypatch, [HOURS], pin=None) is None, 'no current set named exactly'
    with pytest.raises(ExportRefused, match='self-test cases are unavailable'):
        read_cases(monkeypatch, [HOURS], failing=GuardViolation('quality workspace is unavailable'))


def test_the_export_writes_the_cases_and_names_them_in_the_readme_and_the_report(export_inputs):
    cases = {'schema': 1, 'set_version': 'set-1', 'cases': [HOURS, PROMISE], 'left_out': 1}
    out = members(render(export_inputs, display_name='Nan-e Khoneh Bakery', cases=cases))
    assert json.loads(out[EVAL_CASES]) == cases
    readme = out['README.md'].decode()
    assert '| `evals/cases.json` | The 2 self-test case(s) you approved' in readme
    report = json.loads(out['export-report.json'])
    assert report['inventory']['self_test_cases'] == {'exported': 2, 'left_out': 1}
    assert report['structural_ok'] is True, 'agentogami check still passes with the evals folder'


@pytest.mark.parametrize('cases', [None, {'schema': 1, 'set_version': 's', 'cases': [], 'left_out': 3}])
def test_with_no_approved_case_no_evals_file_is_written(export_inputs, cases):
    out = members(render(export_inputs, cases=cases))
    assert EVAL_CASES not in out and 'evals/' not in out['README.md'].decode()
    assert json.loads(out['export-report.json'])['inventory']['self_test_cases']['exported'] == 0


def test_the_export_reads_the_cases_before_it_renders():
    """The reader runs in `export`, on the loop, and its document reaches the renderer (not a later, separate call)."""
    import inspect
    source = inspect.getsource(ClientExport.export)
    assert 'cases = await self._cases(principal, wid)' in source and 'woocommerce, cases)' in source
    assert "cases=cases)" in inspect.getsource(ClientExport._render)
    assert client_export.EVAL_CASES == 'evals/cases.json'
