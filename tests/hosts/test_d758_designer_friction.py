"""(the second batch of owner 2026-11-25: "any workflow based or safeguard based ... instruction steps ... that limits
the smartness and flexibility of our system, I don't like it unless you deeply reason for that and you validate it").

Each test replays what the lean designer got back in the live run lean9-uc09-p14-d-r1 (uc09, profile p14, about 110 tool calls, 12
not straight successes) and asserts what the same call returns now. The boundaries that stay keep their own attack tests here.
No model, no network, no database unless the test says so.
"""
import pytest

from brain import designer_ops as ops
from brain import tool_text
from tests.hosts.test_brain_designer_ops import WORDS, Rig, said
from tests.hosts.test_p97a_read_first import CASE_B, V1, V2, V3, replace
from tests.hosts.test_p97b_drop_guard import approval_of, fix_history
from tests.hosts.test_quality_named_risk import owned, principal  # noqa: F401  (fixtures)


def _built_rig(owned):
    """A built agent whose instructions went v1 -> v2 by a fix (the history holds the lines the fix added)."""
    rig = Rig(owned)
    rig.record(f'- [S1] {WORDS}\n')
    rig.run('first', {'op': 'set_purpose', 'text': V1, 'evidence': said()})
    with rig.store.writer(rig.wid):
        status = rig.store.status(rig.wid)
        status['spec_current'] = 1
        rig.store._write_status(rig.wid, status)
    _, one = rig.run('fix-1', replace(V2, base=ops.purpose_hash(V1)))
    assert one['ok'] is True and rig.destination.read().history[0].added
    return rig


# lean9-uc09-p14 calls 97 and 104: load_agent "instructions: This change removes the line ..., added by an earlier fix for ...,
# and that fix would stop working." The designer may have good reason to remove its own earlier line: it lands, and the reply says
# which lines and which fix they came from.
@pytest.mark.parametrize('prompt', ['p13', 'p13l', 'p14'])
def test_a_change_that_removes_an_earlier_fix_line_lands_and_the_reply_names_the_lines(owned, monkeypatch, prompt):
    monkeypatch.setattr(tool_text, 'PROMPT', prompt)
    rig = _built_rig(owned)
    _, dropped = rig.run('drop', replace(V3, CASE_B, base=ops.purpose_hash(V2)))
    assert dropped['ok'] is True, dropped
    assert rig.destination.read().spec['instructions'] == V3 and rig.destination.read().failed_cycles == 0
    removed = dropped['removed_fix_lines']
    lines = [line for _, line in ops.dropped_fix_lines(fix_history().history, V2, V3)]
    assert [item['line'] for item in removed] == lines[:len(removed)] and removed
    assert all('An English greeting was answered in Persian.' in item['fix'] for item in removed), removed
    assert 'removed_fix_lines_note' in dropped and 'never' not in dropped['removed_fix_lines_note'].lower()
    # the history keeps the fact for the next change, and does not claim an approval nobody gave
    what = rig.destination.read().history[-1].what
    assert 'earlier fix line' in what and 'the client approved' not in what


def test_at_p12_the_rollback_still_refuses_a_change_that_removes_an_earlier_fix_line(owned, monkeypatch):
    monkeypatch.setattr(tool_text, 'PROMPT', 'p12')
    rig = _built_rig(owned)
    _, dropped = rig.run('drop', replace(V3, CASE_B, base=ops.purpose_hash(V2)))
    assert dropped['ok'] is False and dropped['refusals'][0]['rule'] == 'drop-guard'
    approval = approval_of(fix_history(), V2, V3)
    _, approved = rig.run('approved', replace(V3, CASE_B, base=ops.purpose_hash(V2), approved_by=said(approval)),
                          user_texts=(approval,))
    assert approved['ok'] is True and 'the client approved' in rig.destination.read().history[-1].what


# lean9-uc09-p14 calls 34 and 98: ws_edit "Value error, ws_edit needs task (the task id create_task returned; list_tasks shows
# yours)." The file tools take the conversation's task when the call leaves it out (Hermes's file tools take theirs from their
# environment). These are the run's own inputs.
LEAN9_EDITS = [
    {"new": "4. Do not comment on today's date or say the file looks old; you do not know today's date. Report the week the tool "
            "reports.\n5. If no file is attached,", "old": "4. If no file is attached,", "path": "work/agent/instructions.md"},
    {"new": 'quotes:\n  instructions: "I will upload a report I was happy with and my rules for it."\n', "old": "quotes:\n",
     "path": "work/agent/agent.yaml"},
]


@pytest.mark.parametrize('value', LEAN9_EDITS, ids=['call-34', 'call-98'])
def test_a_file_call_without_task_validates_and_leaves_the_task_to_the_conversation(value):
    from agentogami.capabilities.tasks.coding_files import EditInput, GlobInput, GrepInput, ReadInput
    from agentogami.capabilities.tasks.workspace import _ListInput, _WriteInput
    assert EditInput.model_validate(value).task is None
    assert _WriteInput.model_validate({'path': value['path'], 'content': value['new']}).task is None
    assert ReadInput.model_validate({'path': value['path']}).task is None
    assert _ListInput.model_validate({}).task is None and GlobInput.model_validate({'pattern': '**/*'}).task is None
    assert GrepInput.model_validate({'pattern': 'quotes'}).task is None


def test_a_task_that_is_sent_is_still_checked():
    from pydantic import ValidationError
    from agentogami.capabilities.tasks.coding_files import EditInput
    for task in (' ', 'line\nbreak', 7):
        with pytest.raises(ValidationError):
            EditInput.model_validate({**LEAN9_EDITS[0], 'task': task})


def test_the_default_is_the_one_open_task_and_several_are_named_never_guessed():
    from agentogami.capabilities.tasks.adapter import TaskRefused
    from agentogami.hosts.task_files import chosen_task
    assert chosen_task([('task_a', 'Write the report')]) == 'task_a'
    with pytest.raises(TaskRefused, match='No task is open in this conversation'):
        chosen_task([])
    with pytest.raises(TaskRefused) as several:
        chosen_task([('task_a', 'Write the report'), ('task_b', 'Check the  numbers\nagain')])
    assert 'task_a (Write the report)' in several.value.model_reason and 'task_b (Check the numbers again)' in several.value.model_reason
    assert several.value.model_reason.startswith('2 tasks are open in this conversation')


def test_a_write_that_left_task_out_is_the_run_seeing_the_file_of_the_conversations_task():
    """'s staleness check, kept: the run's own write without `task` counts as seeing that file of the default task, and a file
    somebody else changed since is still refused."""
    from agentogami.capabilities.tasks.adapter import TaskRefused
    from agentogami.hosts.task_files import TaskFilePreflight
    from tests.hosts.test_task_file_preflight import ROW, _pair
    rows = _pair('ws_edit', {'path': 'work/agent/agent.yaml', 'old': 'a', 'new': 'b'},
                 {'path': 'work/agent/agent.yaml', 'sha256': ROW['sha256'], 'size': ROW['size'], 'files_revision': 1})
    assert TaskFilePreflight(None).last_seen(rows, 'task_wb', 'work/agent/agent.yaml', ROW, default='task_wb')
    assert TaskFilePreflight(None).last_seen(rows, 'task_other', 'work/agent/agent.yaml', ROW, default='task_wb') == []
    changed = {**ROW, 'sha256': 'b' * 64, 'files_revision': 4}
    with pytest.raises(TaskRefused, match='changed since you last read or wrote it'):
        TaskFilePreflight(None).last_seen(rows, 'task_wb', 'work/agent/agent.yaml', changed, default='task_wb')


# The leftover (audit row 2): ws_read's default page (50 KiB of text) was larger than its result bound (10,000 tokens, one a
# byte), so a whole-file read of a 12 KB file came back saved as an artifact. A page now fits the tool's own bound.
@pytest.mark.parametrize('size', [12_000, 60_000])
def test_a_default_ws_read_page_fits_the_tools_own_result_bound_and_is_never_spilled(size):
    import asyncio
    from pydantic_ai.messages import ToolReturnPart
    from agentogami.capabilities.tasks import coding_files
    from agentogami.kernel.dispatch.spill import result_limit, result_tokens
    line = '2026-08-17,"Harbour shop",Plants\t181,350,"6,615 \\ GBP"\n'
    content = line * (size // len(line) + 1)
    [spec] = [binding.spec for binding in coding_files.make_tools(None, artifacts=None, idempotency_window_s=60.0)
              if binding.spec.name == 'ws_read']
    reader = coding_files.CodingFiles(None, artifacts=None)

    async def raw(task, path):
        return {'file_id': 'f1', 'sha256': 'a' * 64, 'files_revision': 3, 'size': len(content)}, content.encode()
    reader.raw = raw
    page = asyncio.run(reader.read('task_wb', 'work/inputs/sales.csv'))
    shown = ToolReturnPart(tool_name='ws_read', content=page, tool_call_id='c1')
    assert result_tokens(shown, untrusted=True) <= result_limit(spec), 'the page would be spilled'
    if len(content.encode()) <= 20_000:
        assert page['next_offset'] is None and page['content'] == content, 'a 12 KB file comes back whole in one read'
    else:
        assert page['next_offset'] is not None and page['truncated'] is True and content.startswith(page['content'])


# lean9-uc09-p14 call 43: try_agent "'work/inputs/defects-test.csv' is not one of the client's uploaded text files". A try may run
# on a file the designer wrote on its workbench; the try then says the file is its own, not the client's material.
def _trials(uploads, workbench):
    from agentogami.hosts.agent_trial import AgentTrials
    trials = object.__new__(AgentTrials)

    async def staged():
        return uploads

    async def work_file(path):
        return workbench.get(path)
    trials._uploads, trials._work_file = staged, work_file
    return trials


UPLOAD = {'work/inputs/uc09-weekly-sales-sample.csv': ('uc09-weekly-sales-sample.csv', 'week,channel,revenue\n')}


def test_a_try_attaches_a_file_the_designer_wrote_and_the_try_names_it_as_the_designers_own():
    import asyncio
    from agentogami.hosts.agent_trial import OWN_FILES_NOTE, pasted
    trials = _trials(UPLOAD, {'work/tests/defects-test.csv': 'week,channel,revenue\n2026-08-17,Online,-5\n'})
    turns, files = asyncio.run(trials._inputs({'turns': ["Here is this week's export. Write the Monday report."],
                                               'attach': ['work/tests/defects-test.csv', 'work/inputs/uc09-weekly-sales-sample.csv']}))
    assert [name for name, _ in files] == ['work/tests/defects-test.csv', 'uc09-weekly-sales-sample.csv']
    assert '[File: defects-test.csv]' in pasted(files) and 'work/tests' not in pasted(files), 'pasted as a client would paste it'
    document = trials._document('trial:s', 1, [], None, [name for name, _ in files])
    assert document['own_files'] == ['work/tests/defects-test.csv'] and document['own_files_note'] == OWN_FILES_NOTE
    assert 'not evidence about the client' in OWN_FILES_NOTE
    # a try on the client's upload alone says nothing of the kind
    assert 'own_files' not in trials._document('trial:s', 1, [], None, ['uc09-weekly-sales-sample.csv'])


@pytest.mark.parametrize('path, why', [
    ('work/inputs/defects-test.csv', 'nor a file on your workbench'),   # the run's own call: run_code's file was never kept
    ('work/tests/missing.csv', 'nor a file on your workbench'),
    ('../etc/passwd', 'is not a file under work/'),                       # path confinement stays
    ('/work/x.csv', 'is not a file under work/'),
    ('work/../secrets.txt', 'is not a file under work/'),
    ('notes/x.csv', 'is not a file under work/'),
])
def test_a_try_still_refuses_a_path_outside_work_and_a_file_that_does_not_exist_with_the_cause(path, why):
    import asyncio
    from agentogami.hosts import draft_trial as dt
    trials = _trials(UPLOAD, {'work/tests/defects-test.csv': 'x'})
    with pytest.raises(dt.TrialRefused, match=why):
        asyncio.run(trials._inputs({'turns': ['Write the report.'], 'attach': [path]}))


def test_load_agent_lands_a_folder_that_removes_its_own_earlier_fix_line_and_names_the_line(owned, monkeypatch):
    """The live run's own shape (calls 97 and 104): the lean designer's folder drops a line its earlier fix added."""
    from tests.hosts.test_lean_load_agent import UC22, Rig as FolderRig
    monkeypatch.setattr(tool_text, 'PROMPT', 'p14')
    products, store, wid, alice = owned
    rig = FolderRig(products, store, wid, alice)
    assert rig.load('k1', UC22)['ok'] is True
    with store.writer(wid):
        status = store.status(wid)
        status['spec_current'] = 1
        store._write_status(wid, status)
    line = 'Write every email in the language the lead wrote in, even for a one-word reply.'
    fixed = {**UC22, 'instructions.md': UC22['instructions.md'] + line + '\n',
             'agent.yaml': UC22['agent.yaml'] + 'why: A Persian lead was answered in English.\n'}
    assert rig.load('k2', fixed)['ok'] is True and rig.draft().history[-1].added
    removed = rig.load('k3', {**UC22, 'agent.yaml': UC22['agent.yaml'] + 'why: The rules document now covers language.\n'})
    assert removed['ok'] is True and removed['findings'] == [], removed
    assert [item['line'] for item in removed['removed_fix_lines']] == [line]
    assert 'A Persian lead was answered in English.' in removed['removed_fix_lines'][0]['fix']
    assert rig.draft().spec['instructions'] == UC22['instructions.md'].strip()
