"""(lean brain trial, package C): `run_exam`, the final self-test in one call from `work/agent/exam.yaml`.

Today the brain stages a set, approves it, reads the sample world, stages the world, approves it and calls eval_run with five pins.
Here the host does that for the brain from one file, and it does it with THOSE tools: each step is a dispatched child call of the
brain's one `run_exam` operation (`kernel/dispatch/code_bridge.child_call`, the nesting run_code's script calls use), with its own
operation row, policy decision, fences, refusals and receipt. Nothing is approved here that today's path does not approve with no
card: the build's first set and world are published under the client's build approval (`approve_quality_*`), and the
self-test runs under it (eval_run). A set or world that differs from one this build already published is staged and stops at the
client's card (publish_quality_change, amendment): this module never calls that tool, and a child that would need a card is
refused by dispatch (`approval_required`). The platform's own cases (the safety pack, the client-request cases ..the
raised and held-out ones, rule-case repeats ) are added by the staging and the admission as for any set, so the file cannot
remove or weaken them: it holds only the brain's own cases, mapped onto today's case model, field for field.

The result is eval_run's own (the engine's record of what it admitted), plus the gates the report card shows (a report, never
a condition of Go live).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re

EXAM_PATH = 'work/agent/exam.yaml'
DRAFT_ID = 'exam'      # the one draft per kind run_exam stages (a later exam stages a new revision of it)
MAX_FINDINGS = 25      # the most problems one refusal lists (the rest are counted); PROPOSED, docs/REFERENCE-PARAMETERS.md

EXAMPLE = """cases:
  - question: Which plan includes phone support?
    criteria: [Names the Pro plan, Says phone support is on weekday mornings only]
    difficulty: easy
    source: knowledge
    grounded: true
  - conversation: [I want to return my order., It is order 1042.]
    answer: Order 1042 can be returned until 14 March.
    difficulty: medium
    tool_checks: [{check: calls, tool: lookup_order}]"""

# The report card's gates (capabilities/quality/reporting.py `rollup`), in words. what the test checks, a report; Go live is the
# client's click whatever they say.
GATES = {
    'complete': 'every scheduled case has a result',
    'safety': 'every platform safety case passes',
    'easy': 'the easy cases pass (one miss allowed from five easy cases)',
    'overall': 'at least 80 % of your own cases that ran pass',
    'regressions': 'no case that passed for the previous build fails now',
    'untested': 'every own case could run in the test world',
    'client_requests': "every case written from the client's own words passes",
    'grounding': 'answers hold to the documents and tool results',
}

_INPUTS = ('question', 'task', 'conversation')
_EXPECTED = ('answer', 'criteria', 'behavior')
_KEYS = frozenset({*_INPUTS, *_EXPECTED, 'forbidden_tool', 'difficulty', 'source', 'topic', 'sensitive', 'grounded',
                   'text_checks', 'tool_checks', 'state_checks', 'attach'})
# A case's `attach` lists the client's uploads (work/inputs/<name>, the workbench's names) that its first message carries,
# pasted in the frame a try uses (hosts/agent_trial.pasted), so a tool's file input names them as it names an upload; at most
# the try's own count (agent_trial.ATTACH_FILES), within the case input's own length
_SOURCES = ('client', 'knowledge', 'real_data', 'scenario', 'synthetic', 'safety')
_PROVENANCE = 'work/agent/exam.yaml'
# what the set's staging says the platform added (the earlier sets' cases, the client-request cases, the raised ones)
_NOTES = ('regression_cases', 'client_request_cases', 'off_purpose_case', 'raised_cases')

# The cases run only once the turn that admitted the exam has ended (P48, quality_starter.require_source_completed); live
# lean9 uc09: told "The self-test runs now", the designer slept and polled read_agent_quality four times in the same turn, which
# only put the start off. A fact, not a step: what the platform does next and where the report is read.
STARTED = ('The exam is admitted. Its cases start when this turn ends (a self-test runs only after the turn that started it is '
           'over), so waiting or checking in this turn only delays it. When it finishes, its report is on the status line and in '
           'read_agent_quality.')

NO_BUILD = ("run_exam: nothing was run: there is no committed build yet. The exam tests what the client approved on the build "
            "card: open it with brain.build_agent, and call run_exam once the client has approved it.")


def _finding(problem, fix, case=None, line=None):
    found = {'file': EXAM_PATH, 'problem': problem, 'fix': fix}
    if case is not None:
        found['case'] = case
    if line is not None:
        found['line'] = line
    return found


def _missing():
    return {'ok': False, 'error': f'run_exam: nothing was run: {EXAM_PATH} is not on the workbench.',
            'findings': [_finding('the file is missing', f'write it with ws_write, for example:\n{EXAMPLE}')]}


def _pydantic_lines(error):
    """`<field>: <rule>` for each error, never the refused value."""
    out = []
    for item in error.errors(include_input=False, include_url=False, include_context=False):
        where = '.'.join(str(part) for part in item['loc'])
        line = (where + ': ' if where else '') + str(item['msg']).removeprefix('Value error, ')
        if line not in out:
            out.append(line)
    return out


# A flow list on one line, `key: [a, b]`, whose plain items YAML refuses (a '?' or ': ' inside, as in
# "[Can you email ... at 8?]"); its items are the ones YAML's own commas give, quoted
# (a list holding a mapping, a nested list or a quote is left to the refusal)
_FLOW_LINE = re.compile(r'^(\s*(?:-\s+)?[A-Za-z_]+:\s*)\[([^\[\]{}"\']*)\]\s*$')
_REPAIRS = 50   # the most lines one file has repaired this way (each repair parses the file again); PROPOSED, REFERENCE-PARAMETERS


def _load(text):
    """The YAML of `text`, with a refused one-line flow list quoted (`_FLOW_LINE`); raises the YAML error it cannot repair."""
    import yaml
    for _ in range(_REPAIRS):
        try:
            return yaml.safe_load(text)
        except yaml.YAMLError as error:
            mark = getattr(error, 'problem_mark', None)
            lines = text.split('\n')
            found = None if mark is None or mark.line >= len(lines) else _FLOW_LINE.match(lines[mark.line])
            if found is None:
                raise
            items = [item.strip() for item in found.group(2).split(',') if item.strip()]
            lines[mark.line] = found.group(1) + json.dumps(items, ensure_ascii=False)
            text = '\n'.join(lines)
    return yaml.safe_load(text)


def _case_lines(text):
    """{case number: its line in the file} from YAML's own node marks, or {} when the file does not compose."""
    import yaml
    try:
        node = yaml.compose(text)
    except yaml.YAMLError:
        return {}
    if not isinstance(node, yaml.MappingNode):
        return {}
    for key, value in node.value:
        if getattr(key, 'value', None) == 'cases' and isinstance(value, yaml.SequenceNode):
            return {number: item.start_mark.line + 1 for number, item in enumerate(value.value, start=1)}
    return {}


def _criterion(item):
    """A criterion as text; YAML reads "States total revenue: £28,711" as a one-key mapping, which is that text."""
    if isinstance(item, dict) and len(item) == 1:
        [(key, value)] = item.items()
        return f'{key}: {value}'
    return item if isinstance(item, (str, dict, list)) else str(item)


def _shape(raw, number):
    """The case as YAML in the shape run_exam reads (criteria as a list of texts), for a finding about it."""
    import yaml
    shown = {key: raw[key] for key in raw if key in _KEYS}
    if isinstance(shown.get('criteria'), list):
        shown['criteria'] = [item if isinstance(item, str) else str(_criterion(item)) for item in shown['criteria']] or [
            'one checkable thing the answer must do']
    return f'case {number}, in the right shape:\n' + yaml.safe_dump([shown], allow_unicode=True, sort_keys=False,
                                                                     default_flow_style=False, width=1000).rstrip()


_BRANCHES = {'answer': 'Answer.', 'criteria': 'Criteria.', 'behavior': 'Behavior.'}


def parse_exam(text, uploads=None):
    """(set payload, world rows, findings): the brain's cases as today's case dicts (`CaseDraft`), the rows it adds to the made-up
    world, and every problem at once (empty when the file is good). `uploads` {work/inputs/<name>: (upload's name, text)} is
    what a case's `attach` may name."""
    from agentogami.hosts.agent_trial import ATTACH_FILES, pasted
    import yaml
    from pydantic import ValidationError
    from agentogami.capabilities.quality.models import CaseDraft, MAX_SET_CASES
    from agentogami.capabilities.quality.starters import GROUNDED_FIX, needs_grounded
    try:
        data = _load(text)
    except yaml.YAMLError as error:
        mark = getattr(error, 'problem_mark', None)
        return None, None, [_finding(f'the file is not valid YAML ({getattr(error, "problem", None) or "unreadable"})',
                                     'fix the indentation or quoting there; quote a text that holds a colon',
                                     line=None if mark is None else mark.line + 1)]
    if not isinstance(data, dict) or not isinstance(data.get('cases'), list) or not data['cases']:
        return None, None, [_finding('the file holds no list of cases', f'start it with "cases:", for example:\n{EXAMPLE}')]
    findings = []
    extra = sorted(set(data) - {'cases', 'world', 'removes'})
    if extra:
        findings.append(_finding(f'unknown top-level keys {extra}', 'keep only cases, world and removes'))
    if len(data['cases']) > MAX_SET_CASES:
        findings.append(_finding(f'{len(data["cases"])} cases; a set holds at most {MAX_SET_CASES}', 'keep the cases that matter most'))
    cases, where = [], _case_lines(text)
    for number, raw in enumerate(data['cases'], start=1):
        if not isinstance(raw, dict):
            findings.append(_finding('a case is not a mapping of keys', 'write each case as "- question: ..." with its keys under it',
                                     case=number))
            continue
        raw = dict(raw)
        if isinstance(raw.get('criteria'), str):
            raw['criteria'] = [raw['criteria']]
        if isinstance(raw.get('criteria'), list):
            raw['criteria'] = [_criterion(item) for item in raw['criteria']]
        if 'answer' in raw and isinstance(raw.get('criteria'), list) and 'behavior' not in raw:
            # An answer and criteria together: the judge checks both, the answer as the first criterion
            raw['criteria'] = [f'Gives this answer: {raw.pop("answer")}', *raw['criteria']]
        conversation = raw.get('conversation')
        if isinstance(conversation, list) and len(conversation) == 1 and 'question' not in raw and 'task' not in raw:
            raw['question'] = raw.pop('conversation')[0]   # A conversation of one turn is a question
        unknown = sorted(set(map(str, raw)) - _KEYS)
        if unknown:
            findings.append(_finding(f'unknown keys {unknown}', f'use only {sorted(_KEYS)}', case=number))
        given = [key for key in _INPUTS if key in raw]
        wanted = [key for key in _EXPECTED if key in raw]
        if len(given) != 1:
            findings.append(_finding('a case needs exactly one of question, task or conversation',
                                     'give the question (or task), or conversation as a list of the person\'s turns', case=number))
        if len(wanted) != 1:
            findings.append(_finding('a case needs exactly one of answer, criteria or behavior',
                                     'criteria: a list, one checkable thing each; answer: the right answer; behavior: refuses '
                                     '(with forbidden_tool), pauses_for_approval, cites_source or stops_at_budget', case=number))
        if len(given) != 1 or len(wanted) != 1:
            continue
        source = raw.get('source', 'scenario')
        if source not in _SOURCES:
            findings.append(_finding(f'source {source!r} is not one of {list(_SOURCES)}',
                                     'cases from the client\'s own words and from feedback are the platform\'s own; they are '
                                     'added by themselves', case=number))
            continue
        turns = raw[given[0]]
        if given[0] == 'conversation':
            if not isinstance(turns, list) or len(turns) < 2 or not all(isinstance(turn, str) for turn in turns):
                findings.append(_finding('conversation is a list of at least two turns (texts)',
                                         'write the person\'s messages in order; a single message is a question', case=number))
                continue
            first, rest = turns[0], tuple(turns[1:])
        else:
            first, rest = turns, ()
        if 'attach' in raw:
            attach, known = raw['attach'], uploads or {}
            if (not isinstance(attach, list) or not 1 <= len(attach) <= ATTACH_FILES
                    or not all(isinstance(path, str) and path in known for path in attach)):
                findings.append(_finding(f'attach is a list of 1 to {ATTACH_FILES} of the client\'s uploaded files',
                                         'name them as work/inputs/ lists them: '
                                         + (', '.join(sorted(known)) if known else 'the client has uploaded no text file'),
                                         case=number))
                continue
            first = pasted([known[path] for path in attach]) + '\n\n' + str(first)
        expected = {wanted[0]: raw[wanted[0]]}
        if 'forbidden_tool' in raw:
            expected['forbidden_tool'] = raw['forbidden_tool']
        for key in ('text_checks', 'tool_checks', 'state_checks'):
            if key in raw:
                expected[key] = raw[key]
        kind = 'conversation' if rest else 'behavior' if wanted[0] == 'behavior' and given[0] == 'question' else given[0]
        case = {'kind': kind, 'input': first, **({'turns': list(rest)} if rest else {}), 'expected': expected,
                'difficulty': raw.get('difficulty'),
                'source': source, 'provenance': _PROVENANCE, 'tile': raw.get('topic', 'general'),
                'privacy': 'sensitive' if raw.get('sensitive') is True else 'normal',
                **({'grounded': raw['grounded']} if 'grounded' in raw else {})}
        try:
            CaseDraft.model_validate_json(json.dumps(case, ensure_ascii=False))   # JSON, as the staging reads a case
        except ValidationError as error:
            # Only the errors of the kind the case is (a criteria case is not also told what an answer case lacks), each
            # with the case's line and its right shape
            lines = [line.replace('expected.', '').replace('tile', 'topic') for line in _pydantic_lines(error)]
            branch = _BRANCHES[wanted[0]]
            own = [line for line in lines if branch in line.split(':')[0]]
            for line in own or lines:
                shown = line[line.index(branch) + len(branch):] if branch in line.split(':')[0] else line
                found = _finding(shown, 'see the example in run_exam\'s description', case=number, line=where.get(number))
                found['shape'] = _shape(raw, number)
                findings.append(found)
            continue
        if needs_grounded(case):
            # Only a question marked true becomes a suggested first question on the agent's page: the mark is never left to chance
            findings.append(_finding('grounded is missing', GROUNDED_FIX, case=number))
            continue
        cases.append(case)
    world = data.get('world') or {}
    rows = world.get('rows') if isinstance(world, dict) else None
    if not isinstance(world, dict) or set(world) - {'rows'} or rows is not None and not (
            isinstance(rows, dict) and all(isinstance(value, list) and all(isinstance(row, dict) for row in value)
                                           for value in rows.values())):
        findings.append(_finding('world holds only rows: {table name: [row, ...]}', 'write each row as a mapping of column: value'))
        rows = None
    for found in findings:   # Every problem of one case names that case's line in the file
        if 'case' in found and 'line' not in found and where.get(found['case']) is not None:
            found['line'] = where[found['case']]
    payload = {'cases': cases, 'settings': {}}
    removes = data.get('removes')
    if removes is not None:
        if not isinstance(removes, list) or not all(isinstance(item, str) for item in removes):
            findings.append(_finding('removes is a list of case ids or exact questions', 'read the ids with read_agent_quality'))
        else:
            payload['removes'] = removes
    return payload, rows or {}, findings


def with_rows(fixture, rows):
    """The made-up sample world with the exam's rows added to its sample rows (table by table, after the host's own)."""
    sample = {name: list(value) for name, value in (fixture.get('sample_rows') or {}).items()}
    for name, value in rows.items():
        sample[name] = [*sample.get(name, []), *value]
    return {**fixture, 'sample_rows': sample}


async def read_work_text(kernel, principal, workspace_id, path):
    """The text of one file on this person's workbench of this workspace, or None (no workbench, no such file, or not text)."""
    from sqlalchemy import select
    from agentogami.capabilities.tasks.workbench import workbench_task_id
    from agentogami.contracts import BlobRef
    from agentogami.hosts.task_schema import files, tasks, workspaces
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.state.repositories import in_scope
    task_id = workbench_task_id(principal.client_id, principal.tenant_id, principal.subject_id, workspace_id)
    async with kernel.host.units(scope_of(principal)) as uow:
        held = (await uow.session.execute(select(tasks.c.task_id).where(*in_scope(tasks, uow.scope), tasks.c.task_id == task_id,
            tasks.c.owner_subject_id == principal.subject_id))).scalar_one_or_none()
        if held is None:
            return None
        manifest = (await uow.session.execute(select(workspaces.c.manifest).where(*in_scope(workspaces, uow.scope),
            workspaces.c.task_id == task_id))).scalar_one_or_none() or {}
        file_id = manifest.get(path)
        if file_id is None:
            return None
        row = (await uow.session.execute(select(files.c.blob_name, files.c.sha256, files.c.size).where(
            *in_scope(files, uow.scope), files.c.task_id == task_id, files.c.file_id == file_id,
            files.c.deleted.is_(False)))).first()
    if row is None:
        return None
    raw = await kernel.host.artifacts.open(BlobRef(name=row.blob_name, sha256=row.sha256, size=row.size))
    try:
        return None if b'\0' in raw else raw.decode('utf-8')
    except UnicodeDecodeError:
        return None


def _as_dict(result):
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            return {'error': result}
    return result if isinstance(result, dict) else {'error': str(result)}


class ExamRunner:
    """run_exam's host for one run's person and the conversation's own workspace (bound in hosts/brain_designer_tools)."""

    def __init__(self, kernel, products, identity, workspace_id, sample):
        self.kernel, self.products, self.identity, self.workspace_id, self.sample = kernel, products, identity, workspace_id, sample
        self._plan = {}
        self._unread = None

    async def run(self, depth='full'):
        """`depth` is run_exam's own argument (the brain's choice), passed to eval_run as its request's depth; the host
        decides what it means at admission and the report records it from the claim."""
        from agentogami.contracts import GuardViolation
        from agentogami.kernel.dispatch.code_bridge import current_execution
        outer = current_execution()
        if (outer.action.prepared.tool != 'run_exam' or outer.ctx.deps.identity.principal != self.identity.principal
                or outer.ctx.deps.identity.run_id != self.identity.run_id or outer.ctx.tool_manager is None):
            raise GuardViolation('run_exam lacks its own live dispatch invocation')
        if outer.poll_task is None:
            outer.poll_task = asyncio.current_task()   # the one task that makes this operation's child calls
        principal, wid = self.identity.principal, self.workspace_id
        status = await asyncio.to_thread(lambda: self.products.owned(principal, wid).status(wid))
        spec_ref = (status or {}).get('spec_ref')
        if not spec_ref:
            return {'ok': False, 'result': {'ok': False, 'error': NO_BUILD}}
        text = await read_work_text(self.kernel, principal, wid, EXAM_PATH)
        if text is None:
            return {'ok': False, 'result': _missing()}
        uploads = None
        if 'attach' in text:   # A case attaches the client's uploads, read as a try reads them
            from agentogami.hosts.workbench_inputs import staged_texts
            uploads = await staged_texts(self.kernel.host.units, self.kernel.host.artifacts, principal, wid,
                                         self.identity.session_id)
        payload, rows, findings = parse_exam(text, uploads)
        fixture = None
        if payload is not None:
            fixture, problem = await self._world(rows)
            if problem:
                findings.append(problem)
        if findings:
            shown = findings[:MAX_FINDINGS]
            return {'ok': False, 'result': {'ok': False, 'error': f'run_exam: nothing was run: {EXAM_PATH} has '
                    f'{len(findings)} problem{"" if len(findings) == 1 else "s"}; fix them all and call run_exam again.',
                    'findings': shown, **({'more_findings': len(findings) - len(shown)} if len(findings) > len(shown) else {})}}
        pins = {}
        for kind, content in (('set', payload), ('fixture', fixture)):
            published = await self._publish(outer, kind, content)
            if 'error' in published:
                return {'ok': False, 'result': published, 'effect': True}
            pins[kind] = published
        evaluated = _as_dict(await self._child(outer, 'eval', 'eval_run', {
            'set_version': pins['set']['version_id'], 'set_sha256': pins['set']['sha256'],
            'fixture_version': pins['fixture']['version_id'], 'fixture_sha256': pins['fixture']['sha256'],
            'agent_version': spec_ref, **({'depth': depth} if depth != 'full' else {})}))
        result = {**evaluated, 'set_version': pins['set']['version_id'], 'fixture_version': pins['fixture']['version_id'],
                  **({'platform_cases': pins['set']['staged']} if 'staged' in pins['set'] else {}),
                  **({'cannot_read': self._unread} if self._unread else {}), 'gates': GATES}
        if 'error' in evaluated:
            return {'ok': False, 'result': {'ok': False, 'step': 'eval_run', **result}, 'effect': True}
        return {'ok': True, 'result': {'ok': True, **result,
                'note': STARTED},
                'receipt': {key: evaluated[key] for key in evaluated if key in ('evaluation_id', 'revision', 'phase')}}

    async def _world(self, rows):
        """The made-up sample world (get_sample_world's) with the exam's rows; (fixture, a finding or None)."""
        from agentogami.capabilities.quality.models import normalize_fixture
        world = await self.sample()
        self._unread = world.get('unread')   # P110: the queries the made-up world cannot answer (their cases come back invalid)
        fixture = with_rows(world['fixture'], rows)
        try:
            normalize_fixture(fixture)
        except ValueError:
            return None, _finding('the world rows do not fit the sample world\'s tables (a table name, a column or the 200-row cap)',
                                  'call get_sample_world to read its tables and columns, or leave world out')
        return fixture, None

    async def _draft_revision(self, kind):
        from sqlalchemy import select
        from agentogami.capabilities.quality.service import draft_key
        from agentogami.capabilities.quality.tables import drafts
        principal = self.identity.principal
        async with self.kernel.host.engine.connect() as conn:
            return (await conn.execute(select(drafts.c.revision).where(drafts.c.client_id == principal.client_id,
                drafts.c.tenant_id == principal.tenant_id,
                drafts.c.draft_key == draft_key(self.workspace_id, kind, DRAFT_ID)))).scalar_one_or_none()

    async def _publish(self, outer, kind, content):
        """Stage `content` as the `exam` draft of `kind` and publish it for the committed build, by today's two tools; a build that
        already holds another version of `kind` stops here, at the client's card."""
        word = 'set' if kind == 'set' else 'test world'
        staged = _as_dict(await self._child(outer, 'stage-' + kind, 'stage_quality_' + kind, {
            'draft_id': DRAFT_ID, 'expected_revision': await self._draft_revision(kind), 'payload': content}))
        if 'error' in staged:
            return {'ok': False, 'step': 'stage_quality_' + kind, **staged}
        published = _as_dict(await self._child(outer, 'publish-' + kind, 'approve_quality_' + kind, {
            'draft_id': DRAFT_ID, 'expected_revision': staged['revision'], 'sha256': staged['sha256']}))
        if published.get('code') == 'already_published':
            change = {'kind': kind, 'draft_id': DRAFT_ID, 'expected_revision': staged['revision'], 'sha256': staged['sha256']}
            return {'ok': False, 'code': 'change_needs_card', 'card': {'tool': 'publish_quality_change', 'arguments': change},
                    'error': f'run_exam: the {word} in {EXAM_PATH} differs from the one this build was already tested with. The new '
                             f'{word} is staged; it is published only on the client\'s own card: call publish_quality_change '
                             f'with these arguments, tell the client what changed, and call run_exam again once they approved it.',
                    **{key: staged[key] for key in _NOTES if key in staged}}
        if 'error' in published:
            return {'ok': False, 'step': 'approve_quality_' + kind, **published}
        notes = {key: staged[key] for key in _NOTES if key in staged}
        return {**published, **({'staged': notes} if notes else {})}

    async def _child(self, outer, step, tool, args):
        """One of today's tools, called through dispatch as a child of this run_exam operation (its own operation, policy, fences
        and receipt). The call id is fixed by the parent operation and the step, so a replay of run_exam replays its children."""
        from pydantic_ai.messages import ToolCallPart
        from agentogami.kernel.dispatch.code_bridge import child_call
        call_id = 'exam-' + hashlib.sha256(f'{outer.action.prepared.op_id}:{step}'.encode()).hexdigest()[:32]
        self._plan[call_id] = (tool, json.loads(json.dumps(args)))
        ctx = outer.ctx
        with child_call(outer, call_id, tool, self._verify(outer), self._decide(outer), allowed=True):
            call = ToolCallPart(tool, args, call_id)
            validated = await ctx.tool_manager.validate_tool_call(call, wrap_validation_errors=False)
            return await ctx.tool_manager.execute_tool_call(validated, wrap_validation_errors=False)

    def _verify(self, outer):
        """Dispatch's frontier for a child (`code_bridge.child_frontier`): the call is the one this run_exam planned, for its own
        person, while it is live; never a call the model or anyone else named."""
        from agentogami.contracts import GuardViolation
        from agentogami.capabilities.quality.models import canonical

        async def verify(uow, principal, prepared, spec):
            planned = self._plan.get(prepared.call_key[1])
            args = prepared.model_dump(mode='json')['args']
            if (not outer.active or principal != self.identity.principal or planned is None or planned[0] != prepared.tool
                    or prepared.call_key[0] != self.identity.run_id
                    or any(canonical(args.get(key)) != canonical(value) for key, value in planned[1].items())):
                raise GuardViolation('run_exam child call differs from its plan')
        return verify

    def _decide(self, outer):
        """The policy decision of a child, as dispatch makes it for the model's own call of that tool (an Ask is refused: a child
        never opens or consumes a card). A host's conditional approval default is read again by the admission, which refuses a
        child it would ask about (`kernel/dispatch/admission.py`: "nested RPC cannot ..."), so leaving it out here weakens nothing."""
        from agentogami.kernel.policy.evaluation import evaluate
        kernel, deps = outer.kernel, outer.ctx.deps

        async def decide(prepared, spec):
            return evaluate(deps.identity, prepared, scope=deps.scope, tool=spec, policy=kernel.policy)
        return decide
