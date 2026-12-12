"""A designed tool takes a file of the conversation BY REFERENCE (the `File` annotation), never as retyped text.

The measured problem (lean trial, uc09 outside sets): a pure tool took the client's export as a `str` argument, so on every
reply the model first wrote the whole CSV out again as the tool call's input (one call: 2,635 output tokens, 12.7 s). Now the
tool's code says `export: File`; the model names the file (an attachment's name, or the name of a pasted `[File: name]` block),
and the host gives the confined runner its text, from THIS conversation only. The call's arguments, as recorded, hold the name;
the result records the file's sha256 and size, so an audit can tell exactly what the tool was given.

Unit level here (the grammar, the host's call with a resolver, the paste frame); the served agent, with real uploads and the
attacks across conversations, persons and tenants, is in tests/hosts/test_tool_conversation_files_served.py."""
import hashlib
import logging
from types import SimpleNamespace

import pytest

from agentogami import custom_tools
from agentogami.contracts import OutcomeKind
from agentogami.hosts.custom_tools import CustomTools
from agentogami.kernel.dispatch.conversation_files import (MAX_FILE_INPUT_BYTES, ConversationFile, FileRefused,
                                                         pasted_files)
from agentogami.testing.db import run_async


@pytest.fixture(autouse=True)
def _unconfined_runner(monkeypatch):
    """The tool's own semantics, on the local, unconfined runner opted in by name (agentogami/testing/custom_tools_local.py)."""
    from agentogami.testing.custom_tools_local import allow_unconfined
    allow_unconfined(monkeypatch)


HASH = 'sha256:' + 'c' * 64
MANIFEST = {'name': 'weekly_total', 'version': 1, 'purpose': 'The revenue total of one weekly export', 'side_effects': False,
            'secret_refs': [], 'egress': [], 'dependencies': [], 'reads': [], 'writes': [], 'traces_to': []}
# What a designer now writes for the weekly report: the export is a file of the conversation, the week an ordinary argument.
CODE = ('import csv\nimport hashlib\n\n\n'
        'def weekly_total(export: File, week: str = "") -> dict:\n'
        '    """The revenue total of one weekly export."""\n'
        '    rows = [row for row in csv.DictReader(export.splitlines()) if not week or row["week"] == week]\n'
        '    return {"rows": len(rows), "revenue": round(sum(float(row["revenue"]) for row in rows), 2),\n'
        '            "received": hashlib.sha256(export.encode("utf-8")).hexdigest()}\n')
EXPORT = 'week,channel,revenue\n2026-07-20,Online,120.50\n2026-07-27,Online,99.50\n2026-07-27,Harbour shop,300.00\n'


def test_a_file_input_is_declared_by_its_annotation_and_the_model_is_asked_for_its_name_not_its_text():
    declaration = custom_tools.declaration_of(MANIFEST, CODE, HASH)
    assert declaration['params'] == [{'name': 'export', 'type': 'string', 'required': True},
                                     {'name': 'week', 'type': 'string', 'required': False}]
    assert declaration['files'] == ['export']
    assert custom_tools.files_of(declaration) == ('export',)
    module = custom_tools.module_name(declaration)
    assert custom_tools.read_declaration(module, custom_tools.source_of(declaration)) == declaration
    [tool] = custom_tools.custom_tool(declaration)
    schema = tool.spec.input_model.model_json_schema()
    assert 'name of a file of this conversation' in schema['properties']['export']['description']
    assert 'description' not in schema['properties']['week']
    assert 'never its text' in tool.fn.__doc__
    # a tool with no file input keeps its declaration exactly (its module name, so every registered tool is unchanged)
    plain = custom_tools.declaration_of(MANIFEST, CODE.replace('export: File', 'export: str'), HASH)
    assert 'files' not in plain


def test_a_tool_that_changes_things_cannot_take_a_file_by_reference():
    """An approval binds the exact arguments (invariant 3); a file named by reference would need its content's digest
    in that binding, which no write path has, so a write keeps text arguments."""
    manifest = {**MANIFEST, 'side_effects': True, 'egress': ['api.example.com']}
    with pytest.raises(ValueError, match='only reads'):
        custom_tools.declaration_of(manifest, CODE, HASH)


def test_a_declaration_edited_to_name_a_file_its_code_does_not_take_is_refused():
    declaration = custom_tools.declaration_of(MANIFEST, CODE, HASH)
    for files in (['week'], ['export', 'export'], [], 'export'):
        with pytest.raises(ValueError):
            custom_tools.check({**declaration, 'files': files})


class _Files:
    """A resolver as dispatch's (kernel/dispatch/conversation_files.ConversationFiles) answers: one conversation's files."""

    def __init__(self, files):
        self.files, self.asked = files, []

    async def find(self, deps, reference):
        self.asked.append((deps, reference))
        if reference in self.files:
            return ConversationFile(reference, self.files[reference], 'attachment', 'a' * 32)
        from agentogami.kernel.dispatch.conversation_files import _listing
        raise FileRefused(_listing(reference, [{'display_name': name} for name in sorted(self.files)], []))

    async def names(self, deps):
        from agentogami.kernel.dispatch.conversation_files import _names
        return _names([{'display_name': name} for name in sorted(self.files)], [])


def _bound(files, code=CODE):
    tools = CustomTools(files=files)
    [tool] = custom_tools.custom_tool(custom_tools.declaration_of(MANIFEST, code, HASH))
    [bound] = tools.bind(None, (tool,))
    return tools, bound


def test_the_tool_gets_the_files_text_and_the_result_records_its_digest():
    files = _Files({'weekly.csv': EXPORT})
    tools, _ = _bound(files)
    declaration = custom_tools.declaration_of(MANIFEST, CODE, HASH)
    outcome = run_async(tools.call(declaration, {'export': 'weekly.csv', 'week': '2026-07-27'}, deps='the run'))
    assert outcome.kind is OutcomeKind.SUCCESS, outcome.model_result
    digest = hashlib.sha256(EXPORT.encode('utf-8')).hexdigest()
    assert outcome.model_result['result'] == {'rows': 2, 'revenue': 399.5, 'received': digest}
    # what the tool was given: the reference, where it came from, its digest and size; never the text
    assert outcome.model_result['files'] == [{'input': 'export', 'name': 'weekly.csv', 'source': 'attachment',
                                              'ref': 'a' * 32, 'sha256': digest, 'bytes': len(EXPORT.encode('utf-8'))}]
    assert files.asked == [('the run', 'weekly.csv')]


@pytest.mark.parametrize('reference', ['../inputs/weekly.csv', 'work/inputs/weekly.csv', '/etc/passwd', 'C:\\x.csv'])
def test_a_reference_is_never_a_path(reference):
    files = _Files({'weekly.csv': EXPORT})
    tools, _ = _bound(files)
    declaration = custom_tools.declaration_of(MANIFEST, CODE, HASH)
    outcome = run_async(tools.call(declaration, {'export': reference}, deps='the run'))
    assert outcome.kind is OutcomeKind.NO_EFFECT_FAILURE
    assert outcome.model_result['error'] == 'file_not_in_conversation'
    assert 'never a path' in outcome.model_result['message']
    assert outcome.model_result['message'].endswith('shown: weekly.csv.')
    assert files.asked == [], 'a path is refused before anything is looked up'


def test_an_unknown_reference_is_refused_with_the_files_that_can_be_named():
    tools, _ = _bound(_Files({'weekly.csv': EXPORT, 'notes.txt': 'n'}))
    declaration = custom_tools.declaration_of(MANIFEST, CODE, HASH)
    outcome = run_async(tools.call(declaration, {'export': 'sales.csv'}, deps='the run'))
    assert outcome.kind is OutcomeKind.NO_EFFECT_FAILURE
    assert outcome.model_result['error'] == 'file_not_in_conversation'
    assert 'notes.txt, weekly.csv' in outcome.model_result['message']
    assert 'nothing ran' in outcome.model_result['message']


def test_an_oversized_file_is_refused_by_name_with_its_size_and_the_limit():
    big = 'week,revenue\n' + '2026-07-27,1.00\n' * (MAX_FILE_INPUT_BYTES // 16 + 1)
    tools, _ = _bound(_Files({'big.csv': big}))
    declaration = custom_tools.declaration_of(MANIFEST, CODE, HASH)
    outcome = run_async(tools.call(declaration, {'export': 'big.csv'}, deps='the run'))
    assert outcome.kind is OutcomeKind.NO_EFFECT_FAILURE
    assert outcome.model_result['error'] == 'file_too_large'
    message = outcome.model_result['message']
    assert 'big.csv' in message and f'{len(big.encode()):,}' in message and f'{MAX_FILE_INPUT_BYTES:,}' in message


def test_without_the_runs_conversation_a_file_input_is_refused_and_nothing_runs():
    tools, _ = _bound(None)
    declaration = custom_tools.declaration_of(MANIFEST, CODE, HASH)
    outcome = run_async(tools.call(declaration, {'export': 'weekly.csv'}))
    assert outcome.kind is OutcomeKind.NO_EFFECT_FAILURE
    assert outcome.model_result['error'] == 'file_unavailable'


def test_the_files_text_reaches_only_the_runner_never_a_log_line(caplog):
    secret_row = 'week,channel,revenue\n2026-07-27,Online,4242.42\n'
    tools, _ = _bound(_Files({'weekly.csv': secret_row}))
    declaration = custom_tools.declaration_of(MANIFEST, CODE, HASH)
    sent = []
    runner = tools.runner

    class Watching:
        async def run(self, owner, payload, *, stop, tenant=None):
            sent.append(payload)
            return await runner.run(owner, payload, stop=stop, tenant=tenant)
    tools.runner = Watching()
    with caplog.at_level(logging.DEBUG):
        outcome = run_async(tools.call(declaration, {'export': 'weekly.csv'}, deps='the run'))
    assert outcome.kind is OutcomeKind.SUCCESS
    assert any('4242.42' in payload.decode('utf-8') for payload in sent), 'the runner received the text'
    assert not any('4242.42' in record.getMessage() for record in caplog.records)
    assert '4242.42' not in repr(outcome.model_result['files'])


def test_the_paste_frame_a_try_uses_is_what_a_reference_finds():
    """One path: a try pastes the attached files into its first turn (hosts/agent_trial.pasted); a file input names such a block
    by its name, as it names an upload."""
    from agentogami.hosts.agent_trial import pasted
    text = pasted([('weekly.csv', EXPORT.rstrip('\n')), ('notes.md', 'Weeks start on Monday.')]) + '\n\nWhich week was best?'
    found = pasted_files(text)
    assert [(item.name, item.text, item.source) for item in found] == [
        ('weekly.csv', EXPORT.rstrip('\n'), 'pasted'), ('notes.md', 'Weeks start on Monday.', 'pasted')]
    assert pasted_files('[File: x.csv]\nno end line') == []


def _driver_run(tmp_path, code, tests, inputs, op_id='op-file-1'):
    """The real scaffold test driver (hosts/scaffold_execution._DRIVER) on a folder laid out as the workbench sandbox lays it:
    the scaffold under .scaffold/, the client's staged uploads under work/inputs/."""
    import subprocess
    import sys
    from agentogami.contracts import ExecResult
    from agentogami.hosts import scaffold_execution
    (tmp_path / '.scaffold').mkdir()
    (tmp_path / '.scaffold' / 'tool.py').write_text(code, encoding='utf-8')
    (tmp_path / '.scaffold' / 'test_tool.py').write_text(tests, encoding='utf-8')
    (tmp_path / 'work' / 'inputs').mkdir(parents=True)
    for name, data in inputs.items():
        (tmp_path / 'work' / 'inputs' / name).write_bytes(data)
    python, flag, driver, nonce = scaffold_execution.argv(sys.executable, op_id)
    ran = subprocess.run([python, flag, driver.replace('/workspace', str(tmp_path)), nonce], capture_output=True, timeout=60,
                         env={'PATH': '/usr/bin:/bin'})
    return scaffold_execution.tests_passed(ExecResult(op_id=op_id, exit_code=ran.returncode,
        stdout_excerpt=ran.stdout.decode('utf-8', 'replace'), stderr_excerpt=ran.stderr.decode('utf-8', 'replace'),
        truncated=False, timed_out=False, scratch_files=(), journal_ref='j'), op_id), ran


TESTS_ON_THE_SAMPLE = (
    'def test_the_real_sample_week():\n'
    '    assert weekly_total(input_file("weekly.csv"), week="2026-07-27")["revenue"] == 399.5\n\n\n'
    'def test_refuses_an_export_without_a_revenue_column():\n'
    '    try:\n        weekly_total(File("week,channel\\n2026-07-27,Online\\n"))\n'
    '    except KeyError:\n        return\n    raise AssertionError("an export without revenue was summed")\n')


def test_a_tools_own_tests_run_it_on_the_clients_real_sample_by_name(tmp_path):
    """`input_file(name)` gives a test the text of an upload staged under work/inputs/, as the served agent's tool gets
    it (a Windows export's line ends and byte-order mark included), and `File` is defined for the tool's annotation."""
    windows = ('﻿' + EXPORT.replace('\n', '\r\n')).encode('utf-8')
    passed, ran = _driver_run(tmp_path, CODE, TESTS_ON_THE_SAMPLE, {'weekly.csv': windows, '_listing.txt': b'weekly.csv 1 KB'})
    assert passed, ran.stderr.decode()[-1500:]


def test_input_file_names_only_the_staged_uploads_and_never_reads_a_path(tmp_path):
    tests = ('def test_a_path():\n    input_file("../.scaffold/tool.py")\n\n\n'
             'def test_refused_unknown():\n    input_file("missing.csv")\n')
    passed, ran = _driver_run(tmp_path, CODE, tests, {'weekly.csv': EXPORT.encode('utf-8')})
    assert not passed
    said = ran.stderr.decode()
    assert "no client file named '../.scaffold/tool.py' under work/inputs/; the files there: weekly.csv" in said, said[-1500:]


def test_a_self_test_case_attaches_the_clients_upload_in_the_frame_a_tool_input_names():
    """An exam case's `attach` pastes the upload into its first message in the try's frame, so the agent's tool names
    it there exactly as it names an upload in a served conversation (one resolver, kernel/dispatch/conversation_files.py)."""
    from agentogami.hosts.brain_exam import parse_exam
    uploads = {'work/inputs/weekly_export.csv': ('weekly export.csv', EXPORT)}
    text = ('cases:\n  - question: What did we take in the week of 27 July?\n    attach: [work/inputs/weekly_export.csv]\n'
            '    answer: "399.50"\n    difficulty: easy\n    grounded: true\n    tool_checks: [{check: calls, tool: weekly_total}]\n')
    payload, _, findings = parse_exam(text, uploads)
    assert findings == []
    [case] = payload['cases']
    assert case['input'].endswith('\n\nWhat did we take in the week of 27 July?')
    [found] = pasted_files(case['input'])
    assert (found.name, found.text) == ('weekly export.csv', EXPORT)
    _, _, findings = parse_exam(text.replace('weekly_export.csv]', 'other.csv]'), uploads)
    [finding] = findings
    assert 'work/inputs/weekly_export.csv' in finding['fix'] and finding['case'] == 1, finding
