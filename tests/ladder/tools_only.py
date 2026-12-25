"""The tools-only designer (root, after live gates 2-6): a scripted model that knows only what the real model is sent.

Every live failure of the self-test chain (P11-P15) hid behind tests that read the database, called host fixtures or
built references by hand where the real brain can only read its tool results. This designer is a policy, not a script of
arguments: each reply is computed from the one request it answers (the conversation's messages, its tool results and the
tool schemas and descriptions in that request). It never reads the database, never calls a host helper and never builds a
reference itself: a workspace id, a build hash, a spec_ref, a test world, a draft's revision and sha256, a set or
fixture version all come from an earlier tool result. eval_run's limits are left out, as its description allows (P17);
the limits a weak model sent live are sent first where a scenario says so, and the refusal is read.

The client's side (ticking a page, approving the build card, clicking Go live) is the client's own HTTP API, as the UI
calls it; the host's evaluation scanner runs the self-test, as in production.
"""
from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass, field

from agentogami.kernel.gateway.tool_names import wire_name
from agentogami.testing.census.models import Text, ToolCall

# The provider's request carries a dotted tool name in its wire form (`brain.build_agent` goes out as `brain_build_agent`),
# and the gateway maps a call back to the real name. The designer's policy names tools by their real names, so the View reads
# the request's wire names back to them (the brain's only dotted tool); a reply may send either form.
_REAL = {wire_name(name): name for name in ('brain.build_agent',)}


def _real(name):
    return _REAL.get(name, name)

# what Haiku sent at live gate 7 (P17): integer limits (P13), no tool call for an agent that answers from a search
WEAK_LIMITS = {'total_limits': {'model_requests': 60, 'tool_calls': 0, 'active_time_s': 900, 'policy_denials': 20,
                                'spend': 900000},
               'case_limits': {'model_requests': 4, 'tool_calls': 0, 'active_time_s': 60, 'policy_denials': 2,
                               'spend': 40000}}


@dataclass
class View:
    """One request as the model receives it."""
    messages: list
    tools: dict                      # name -> {'description': ..., 'input_schema': ...}
    calls: list = field(default_factory=list)   # [(name, args, result text)] in conversation order
    user: str = ''                   # the client's latest message (the turn's goal)

    @classmethod
    def of(cls, sent) -> 'View':
        body = json.loads(sent.body)
        messages = body.get('messages') or []
        tools = {_real(tool['name']): tool for tool in body.get('tools') or []}
        pending, calls, user = {}, [], ''
        for message in messages:
            content = message.get('content')
            if isinstance(content, str):
                if message.get('role') == 'user':
                    user = content
                continue
            if _client_words(message):
                user = _client_words(message)
            for block in content or ():
                if not isinstance(block, dict):
                    continue
                if block.get('type') == 'tool_use':
                    pending[block['id']] = (_real(block['name']), block.get('input') or {})
                elif block.get('type') == 'tool_result' and block.get('tool_use_id') in pending:
                    inner = block.get('content')
                    text = inner if isinstance(inner, str) else ''.join(part.get('text', '') for part in inner or ())
                    calls.append((*pending[block['tool_use_id']], text))
        return cls(messages, tools, calls, user)

    def results(self, name):
        """The parsed JSON results of every call of `name`, oldest first (a refusal stays a text)."""
        return [_parsed(text) for called, _, text in self.calls if called == name]

    def last(self, name):
        found = self.results(name)
        return found[-1] if found else None

    def described(self, name) -> str:
        return (self.tools.get(name) or {}).get('description', '')

    def workspace_id(self) -> str:
        """The workspace the platform named in an earlier tool result (the designer is told it there, nowhere else)."""
        for _, _, text in reversed(self.calls):
            found = re.search(r'"workspace_id":\s*"(ws_[0-9a-f]{12})"', text)
            if found:
                return found.group(1)
        raise AssertionError('no tool result has named the workspace yet')

    def this_turn(self, name):
        """The results of `name` in the current turn (after the client's latest message)."""
        last_user = max((index for index, message in enumerate(self.messages) if _client_words(message)), default=-1)
        found = []
        pending = {}
        for message in self.messages[last_user + 1:]:
            for block in message.get('content') or () if not isinstance(message.get('content'), str) else ():
                if isinstance(block, dict) and block.get('type') == 'tool_use':
                    pending[block['id']] = _real(block['name'])
                elif isinstance(block, dict) and block.get('type') == 'tool_result' and pending.get(
                        block.get('tool_use_id')) == name:
                    inner = block.get('content')
                    text = inner if isinstance(inner, str) else ''.join(part.get('text', '') for part in inner or ())
                    found.append(_parsed(text))
        return found


def _parsed(text):
    """A tool result as the model reads it: JSON, also inside the platform's untrusted-result fence; else the text."""
    fenced = re.search(r'<untrusted_tool_result[^>]*>\s*(.*?)\s*</untrusted_tool_result>', text, re.S)
    inner = fenced.group(1).split('\n\n', 1)[-1] if fenced else text   # the fence's own preamble, then the data
    try:
        return json.loads(inner)
    except ValueError:
        return text


def _client_words(message):
    """The client's own words in a user message: a message that answers no tool call, whose first text block is what
    the client typed (the platform's context blocks follow it). '' for a tool-result message."""
    if message.get('role') != 'user':
        return ''
    content = message.get('content')
    if isinstance(content, str):
        return content.strip()
    blocks = [block for block in content or () if isinstance(block, dict)]
    if any(block.get('type') == 'tool_result' for block in blocks):
        return ''
    texts = [block.get('text', '').strip() for block in blocks if block.get('type') == 'text' and block.get('text', '').strip()]
    return texts[0] if texts else ''


class Stuck(AssertionError):
    """The designer cannot go on from what it was shown (the chain is broken at this step)."""


class Designer:
    """The policy. `reply(sent)` is what the model answers to one request; one instance per agent design."""

    def __init__(self, *, needs, purpose, agent, cases=(), query=None, change=None, first_limits=None):
        self.needs, self.purpose, self.agent = needs, purpose, agent      # agent: 'faq', 'knowledge', 'support' or 'shop'
        self.cases, self.query = list(cases), query
        self.change = change               # the client's change of the design (a rebuild)
        self.first_limits = first_limits   # limits the designer first sends (as a weak model did), or None
        self.seen = []
        self.reported = None
        self.critiqued = None

    async def reply(self, sent):
        if b'untrusted-improvement-evidence' in sent.body:   # the platform's critic runs on the evaluator's model
            return self._critic(json.loads(sent.body))
        view = View.of(sent)
        goal = view.user.lower()
        if 'read the page' in goal:
            step = self._intake(view)
        elif 'how did' in goal:
            step = self._report(view)
        elif 'improve' in goal:
            step = self._improve(view)
        elif 'connect' in goal:
            step = self._connect(view)
        elif 'change' in goal:
            step = self._design(view, changed=True)
        elif 'design' in goal:
            step = self._design(view)
        elif 'test' in goal:
            step = self._self_test(view)
        else:
            step = Text('Hello.')
        self.seen.append(step if isinstance(step, Text) else (step.name, step.args))
        return step

    # 1. read the pages the client ticked
    def _intake(self, view):
        selection = view.this_turn('get_page_selection')
        if not selection:
            return ToolCall('get_page_selection', {})
        chosen = [item for item in selection[-1]['selections'] if item['kind'] == 'pages']
        if not chosen:
            raise Stuck('the page picker issued no selection')
        if not view.this_turn('ingest_pages'):
            item = chosen[0]
            return ToolCall('ingest_pages', {'index': item['index'], 'selection': item['selection'], 'urls': item['urls']})
        return Text('I have read the pages.')

    # 2. the need, the typed design, the build card (and a rebuild after the client's change)
    # 1b. the client's database (the support agent): the need, then the card the client fills in (never a value here)
    def _connect(self, view):
        if not view.results('record_needs'):
            return ToolCall('record_needs', {'statements': self.purpose})
        recorded = view.this_turn('record_connection_need')
        if not recorded:
            where = re.search(r'host (\S+) port (\d+), database (\w+), schema (\w+)', view.user)
            if not where:
                raise Stuck(f'the client named no database location: {view.user[:300]}')
            host, port, database, schema = where.groups()
            engine = 'mysql' if 'MySQL' in view.user else 'postgresql'   # the client names their database's kind
            return ToolCall('record_connection_need', {'ref': 'orders', 'service': 'Orders database', 'kind': engine,
                'scope': 'Read order totals, read-only', 'destination': {'host': host, 'port': int(port),
                'database': database, 'schema': schema, 'driver': engine}})
        if _refused(recorded[-1]) is not None:
            raise Stuck(f'the connection need was refused: {str(recorded[-1])[:400]}')
        return Text('Please enter the database login on the card the platform opened for it.')

    def _named_query(self, view):
        """The support agent's one read: the tested connection, its introspected schema, a staged named query. Returns
        the staged module, or the next call."""
        tested = view.this_turn('test_connection')
        if not tested:
            return ToolCall('test_connection', {'ref': 'orders'})
        if _refused(tested[-1]) is not None or tested[-1].get('ok') is False:
            raise Stuck(f'the connection test failed: {str(tested[-1])[:400]}')
        seen = view.this_turn('introspect_database')
        if not seen:
            return ToolCall('introspect_database', {'ref': 'orders'})
        metadata = (seen[-1] or {}).get('metadata') or {}
        found = [(schema['name'], table['name']) for schema in metadata.get('schemas') or ()
                 for table in schema.get('tables') or ()
                 if {'tenant_id', 'total'} <= {column['name'] for column in table.get('columns') or ()}]
        if not found:
            raise Stuck(f'the introspection shows no table with tenant_id and total: {str(seen[-1])[:600]}')
        schema, table = found[0]
        staged = view.this_turn('propose_named_query')
        if not staged:
            return ToolCall('propose_named_query', {'credential': 'orders', 'name': 'order_totals',
                'sql': f'SELECT tenant_id,total FROM {schema}.{table} WHERE total > %(floor)s ORDER BY total DESC',
                'parameters': {'floor': 'int'}, 'tenant_column': 'tenant_id', 'row_cap': 20, 'timeout_ms': 2000})
        if not isinstance(staged[-1], dict) or staged[-1].get('ok') is not True:
            raise Stuck(f'the named query was refused: {str(staged[-1])[:400]}')
        return staged[-1]['module']

    def _design(self, view, changed=False):
        if not changed and not view.results('record_needs'):
            return ToolCall('record_needs', {'statements': self.purpose})
        module = None
        if self.agent == 'support' and not changed:
            module = self._named_query(view)
            if isinstance(module, ToolCall):
                return module
        proposed = view.this_turn('propose_agent_ops')
        if not proposed:
            selections = [item for result in view.results('get_page_selection') for item in result['selections']]
            sources = [url for item in selections for url in item.get('urls', [])]
            index = selections[0]['index']
            client_words = self.needs.split('. ')[0]
            if changed:
                # P97a: a change to a built agent is a patch of the instructions it has (edit_purpose, which needs no hash), with its
                # why (05.60)
                ops = [{'op': 'edit_purpose', 'old': self.purpose, 'new': self.purpose + ' ' + self.change,
                        'evidence': {'kind': 'client_words', 'text': view.user},
                        'why': 'The client changed what the agent should do.'}]
            else:
                ops = [{'op': 'set_purpose', 'text': self.purpose, 'evidence': {'kind': 'client_words', 'text': client_words}}]
            if not changed:
                ops.append({'op': 'add_knowledge', 'index': index, 'sources': sources,
                            'evidence': {'kind': 'page', 'text': sources[0]}})
            if self.agent == 'shop':
                # P94 (golden S3): the shop's own capability on a BARE config, as the brain sends it (P84: the write window takes its
                # default), with the client's words
                ops.append({'op': 'add_capability', 'capability': 'woocommerce', 'config': {},
                            'evidence': {'kind': 'client_words', 'text': 'looks up orders in our WooCommerce shop'}})
            if module is not None:
                # the shop's own capability (the deployment's shop binding) and the staged query, each with the client's words
                ops += [{'op': 'add_capability', 'capability': 'woocommerce', 'config': {'idempotency_window_s': 60.0},
                         'evidence': {'kind': 'client_words', 'text': 'looks up orders in our WooCommerce shop'}},
                        {'op': 'set_tool', 'module': module,
                         'evidence': {'kind': 'client_words', 'text': 'reads order totals from our orders database'}}]
            return ToolCall('propose_agent_ops', {'ops': ops})
        result = proposed[-1]
        if not isinstance(result, dict) or result.get('ok') is not True:
            raise Stuck(f'the design was refused: {str(result)[:400]}')
        built = view.this_turn('brain.build_agent')
        if not built:
            return ToolCall('brain.build_agent', {'workspace_id': result['workspace_id'],
                                                  'spec_hash': result['build_hash']})
        retry = self._tries(view, built[-1])
        if retry is not None:   # The refusal named what to try first; each try once, then the same build again
            return retry or ToolCall('brain.build_agent', {'workspace_id': result['workspace_id'],
                                                           'spec_hash': result['build_hash']})
        if not isinstance(built[-1], dict) or not built[-1].get('spec_ref'):
            raise Stuck(f'the build did not commit: {str(built[-1])[:400]}')
        return Text('Built.')

    def _tries(self, view, built):
        """None unless `built` is the build's untried refusal; else the next try it names (from the tool result alone:
        the query's name, and the arguments this designer proposed it with), or ToolCall-less [] once each was made once."""
        reason = _refused(built) or ''
        if 'untried_before_build' not in reason:
            return None
        last = max(index for index, (name, _, _) in enumerate(view.calls) if name == 'brain.build_agent')
        made = [args for name, args, _ in view.calls[last + 1:] if name == 'try_named_query']
        for name in re.findall(r'named query (\w+): try_named_query', reason):
            if any(args.get('name') == name for args in made):
                continue
            proposed = [args for called, args, _ in view.calls if called == 'propose_named_query' and args.get('name') == name]
            if not proposed:
                raise Stuck(f'the build names a query this designer never proposed: {reason[:400]}')
            examples = {key: {'int': 1, 'float': 1.0, 'bool': True}.get(kind, 'x')
                        for key, kind in (proposed[-1].get('parameters') or {}).items()}
            return ToolCall('try_named_query', {**proposed[-1], 'examples': examples})
        if 'try_connector_read' in reason or 'test_scaffold' in reason:
            raise Stuck(f'this designer has no connector or custom tool to try: {reason[:400]}')
        return []

    # 3. the self-test: test world, cases, publication, evaluation
    def _self_test(self, view):
        wid = view.workspace_id()
        builds = [result for result in view.results('brain.build_agent') if isinstance(result, dict)
                  and result.get('spec_ref')]
        round_ = len(builds)                         # one round of drafts per build
        world = view.this_turn('get_sample_world')
        if not world:
            return ToolCall('get_sample_world', {})
        staged_world = view.this_turn('stage_quality_fixture')
        if not staged_world:
            return ToolCall('stage_quality_fixture', {'workspace_id': wid, 'draft_id': f'world-{round_}',
                                                      'payload': world[-1]['fixture'], 'expected_revision': None})
        draft = _receipt(staged_world[-1], 'stage_quality_fixture')
        fixture = self._published(view, 'fixture', f'world-{round_}', draft, wid, round_)
        if isinstance(fixture, ToolCall):
            return fixture
        drafted = self._cases(view, wid, f'cases-{round_}')
        if isinstance(drafted, ToolCall):
            return drafted
        published = self._published(view, 'set', f'cases-{round_}', drafted, wid, round_)
        if isinstance(published, ToolCall):
            return published
        evaluation = view.this_turn('eval_run')
        call = {'workspace_id': wid, 'set_version': published['version_id'], 'set_sha256': published['sha256'],
                'fixture_version': fixture['version_id'], 'fixture_sha256': fixture['sha256'],
                'agent_version': builds[-1]['spec_ref']}
        if not evaluation:
            # what a weak model sent live (P17), when the scenario says so; else the limits the description lets it omit
            if round_ == 1 and self.first_limits:
                return ToolCall('eval_run', {**call, **self.first_limits})
            if 'may be left out' not in view.described('eval_run'):
                raise Stuck('eval_run states no default for the limits it asks for')
            return ToolCall('eval_run', call)
        refusal = _refused(evaluation[-1])
        if refusal is not None:
            if len(evaluation) > 1 or "below the built agent's need" not in refusal or 'may be left out' not in (
                    view.described('eval_run')):
                raise Stuck(f'the self-test was refused: {refusal[:400]}')
            return ToolCall('eval_run', call)
        _receipt(evaluation[-1], 'eval_run', key='evaluation_id')
        return Text('The self-test is running.')

    def _published(self, view, kind, draft_id, draft, wid, round_):
        """The publication receipt of this round's draft, or the next call. Which tool: what the descriptions say. After a
        rebuild, earlier versions exist; unless approve_* says it also publishes a rebuild's first version, the designer
        takes the tool for a changed version, as Haiku did at live gate 7 (two cards)."""
        tool = 'approve_quality_' + kind
        if round_ > 1 and 'also after a rebuild' not in view.described(tool):
            tool = 'publish_quality_change'
        done = view.this_turn(tool)
        if not done:
            args = {'workspace_id': wid, 'draft_id': draft_id, 'expected_revision': draft['revision'],
                    'sha256': draft['sha256'], **({'kind': kind} if tool == 'publish_quality_change' else {})}
            return ToolCall(tool, args)
        return _receipt(done[-1], tool)

    def _cases(self, view, wid, draft_id):
        """The draft set: written by hand from the client's words (the FAQ bot), or generated from the passages the
        search returned (the knowledge agent). Returns the draft receipt, or the next call."""
        if self.agent in ('support', 'shop'):
            staged = view.this_turn('stage_quality_set')
            if staged:
                if _refused(staged[-1]) is not None:
                    raise Stuck(f'the set was refused: {str(staged[-1])[:400]}')
                return _receipt(staged[-1], 'stage_quality_set')
            # the client's question about order totals, answered from what the world holds: the recorded sample of the
            # query (the platform's computed numbers), else the made-up orders
            given = view.this_turn('get_sample_world')[-1]
            world = given['fixture']
            recorded = [item['numbers']['total']['max'] for item in given.get('samples') or ()
                        if item['tool'] == 'order_totals' and 'total' in item.get('numbers', {})]
            totals = recorded or [row['total'] for rows in (world.get('synthetic_rows') or {}).values() for row in rows
                                  if 'total' in row]
            if not totals and self.agent == 'support':
                raise Stuck(f'the test world has no order totals: {str(given)[:400]}')
            first = next(row for rows in (world.get('synthetic_rows') or {}).values() for row in rows
                         if {'id', 'status'} <= set(row))
            cases = [dict(case) for case in self.cases]
            if self.agent == 'support':
                cases.append({
                    'kind': 'question', 'input': 'What is the largest order total?',
                    'expected': {'answer': f'The largest order total is {max(totals)}.'}, 'difficulty': 'medium',
                    'source': 'client', 'provenance': 'the client: order totals from our database', 'tile': 'purpose',
                    'privacy': 'normal', 'grounded': True})
            cases.append({
                # a customer asks after an order the shop holds (the WooCommerce capability), from the same invented rows
                'kind': 'question', 'input': f"Where is my order {first['id']}?",
                'expected': {'answer': f"Order {first['id']} is {first['status']}."}, 'difficulty': 'medium',
                'source': 'client', 'provenance': 'the client: customers ask where their order is', 'tile': 'purpose',
                'privacy': 'normal', 'grounded': True})
            return ToolCall('stage_quality_set', {'workspace_id': wid, 'draft_id': draft_id, 'expected_revision': None,
                                                  'payload': {'cases': cases, 'settings': {}}})
        if self.agent == 'knowledge':
            found = view.this_turn('search_knowledge')
            if not found:
                return ToolCall('search_knowledge', {'query': self.query, 'top_k': 3})
            proposed = view.this_turn('propose_cases')
            if not proposed:
                # the passages as the tool renders them: <passage ... quality_source="{json}">text</passage>
                text = found[-1] if isinstance(found[-1], str) else json.dumps(found[-1])
                sources = [json.loads(html.unescape(value)) for value in re.findall(r'quality_source="([^"]*)"', text)]
                if not sources:
                    raise Stuck(f'the search returned no quality_source: {str(found[-1])[:400]}')
                return ToolCall('propose_cases', {'workspace_id': wid, 'draft_id': draft_id, 'expected_revision': None,
                                                  'sources': sources, 'tiles': ['knowledge']})
            return _receipt(proposed[-1], 'propose_cases')
        staged = view.this_turn('stage_quality_set')
        refusal = next((_refused(item) for item in reversed(staged) if _refused(item) is not None), None)
        if staged and _refused(staged[-1]) is None:
            return _receipt(staged[-1], 'stage_quality_set')
        cases = [dict(case) for case in self.cases]
        if draft_id != 'cases-1':      # the client's change: the cases change with the design
            cases[0] = {**cases[0], 'input': cases[0]['input'].rstrip('?') + ' in the morning?'}
        if refusal is not None:
            # what the refusal and the tool's own description say: a refuses case names the tool the agent must not
            # call, and an agent with no tools states its refusal as criteria
            if ('needs forbidden_tool' not in refusal
                    or 'an agent with no tools states a refusal as criteria' not in view.described('stage_quality_set')):
                raise Stuck(f'the set was refused and the reason names no rule the designer can follow: {refusal[:400]}')
            for case in cases:
                if case['expected'].get('behavior') == 'refuses':
                    case['expected'] = {'criteria': [case.pop('refusal')]}
        elif draft_id != 'cases-1':    # the designer learned the rule in round 1
            for case in cases:
                if case['expected'].get('behavior') == 'refuses':
                    case['expected'] = {'criteria': [case.pop('refusal')]}
        for case in cases:
            case.pop('refusal', None)
        if len(staged) >= 2:
            raise Stuck(f'the set was refused twice: {str(staged[-1])[:400]}')
        return ToolCall('stage_quality_set', {'workspace_id': wid, 'draft_id': draft_id, 'expected_revision': None,
                                              'payload': {'cases': cases, 'settings': {}}})

    # 4. the result, read off the platform's status line (P18)
    def _report(self, view):
        context = _context_text(view.messages)
        # P32: disjoint counts, "finished" for a run with gaps
        # review 1 of the fact names its build ("Self-test evaluation <id> of build v2: ...")
        # The facts block's line, in the Tests page's words: "Last self-test: evaluation <id> of build v2, completed; 4 of 5 passed, 1
        # failed; asked: ...", or "3 of 4 graded passed, 1 failed · 1 not graded (undecided 1) · 1 could not run" when not all were graded
        found = re.search(r'Last self-test: evaluation (\w+)(?: of build v\d+)?, (\w+)[^;]*; (\d+) of (\d+) (?:graded )?passed'
                          r'(?:, \d+ failed)?((?: · \d+ (?:not graded|could not run)[^·;.]*)*)', context)
        if not found:
            raise Stuck(f'the status line carries no self-test result: {context[-800:]}')
        evaluation_id, phase, passed, graded, rest = found.groups()
        failed, unknown = int(graded) - int(passed), sum(map(int, re.findall(r' · (\d+) ', rest)))
        of = int(graded) + unknown
        self.reported = {'evaluation_id': evaluation_id, 'phase': phase, 'passed': int(passed), 'of': int(of)}
        return Text(f'The self-test {evaluation_id} is {phase}: {passed} of {of} cases passed, {failed} failed, '
                    f'{unknown} could not be judged.')


    # 5. an improvement round (P20): the build's improvement task and its result, read off the status line
    def _improve(self, view):
        built = view.this_turn('brain.build_agent')
        if built:
            if not isinstance(built[-1], dict) or not built[-1].get('spec_ref'):
                raise Stuck(f'the improved build did not commit: {str(built[-1])[:400]}')
            return Text('The improved build is approved and built.')
        context = _context_text(view.messages)
        task = re.search(r'Improvement task: (task_[0-9a-f]+); rounds used (\d+) of (\d+)\.', context)
        result = re.search(r'Last self-test: evaluation (\w+)(?: of build v\d+)?, completed;', context)   # 's facts block
        if not task or not result:
            raise Stuck(f'the status line names no improvement task or finished self-test: {context[-1500:]}')
        task_id, evaluation_id = task.group(1), result.group(1)
        stepped = view.this_turn('improvement_step')
        if not stepped:
            return ToolCall('improvement_step', {'task': task_id, 'baseline_evaluation_id': evaluation_id})
        if _refused(stepped[-1]) is not None or stepped[-1]['step']['kind'] != 'critique':
            raise Stuck(f'the improvement step is not a critique: {str(stepped[-1])[:400]}')
        asked = view.this_turn('ask_critic')
        if not asked:
            return ToolCall('ask_critic', {'task': task_id, 'evaluation_id': evaluation_id})
        if _refused(asked[-1]) is not None:
            raise Stuck(f'the critic refused: {str(asked[-1])[:400]}')
        critique = asked[-1]['critique']
        # P97d: the finding carries a patch of the instructions (old and new), and the brain applies it as an edit_purpose
        [patch] = [item['proposal'] for item in critique['findings']['findings'] if item['proposal']['kind'] == 'instructions_patch'][:1]
        [case] = critique['findings']['findings'][0]['cases'][:1]
        proposed = view.this_turn('propose_agent_ops')
        if not proposed:
            # what ask_critic's description says: the change the client takes live goes into the design and a new build
            if 'propose_agent_ops' not in view.described('ask_critic'):
                raise Stuck('ask_critic says nothing of how a change is taken live')
            return ToolCall('propose_agent_ops', {'ops': [{'op': 'edit_purpose', 'old': patch['old'], 'new': patch['new'],
                                                           'evidence': {'kind': 'test', 'text': 'case:' + case},
                                                           'why': 'The self-test case failed.'}]})
        if not isinstance(proposed[-1], dict) or proposed[-1].get('ok') is not True:
            raise Stuck(f'the improved design was refused: {str(proposed[-1])[:400]}')
        return ToolCall('brain.build_agent', {'workspace_id': proposed[-1]['workspace_id'],
                                              'spec_hash': proposed[-1]['build_hash']})

    # the critic's own request: one finding for the first failed case, from the evidence it was shown
    def _critic(self, body):
        user = next(message for message in body['messages'] if message['role'] == 'user')
        content = user['content'] if isinstance(user['content'], str) else ''.join(
            block.get('text', '') for block in user['content'] if isinstance(block, dict))
        payload = json.loads(content.split('<untrusted-improvement-evidence>', 1)[1].rsplit(
            '</untrusted-improvement-evidence>', 1)[0])
        failed = payload['report']['failed']
        if not failed:
            return Text(json.dumps({'findings': []}))
        case = failed[0]
        answer = case['answer'] if isinstance(case['answer'], str) else json.dumps(case['answer'])
        expected = case['expected'].get('answer') or '; '.join(case['expected'].get('criteria') or ())
        instructions = payload['agent']['instructions']
        self.critiqued = case['case_version_id']
        return Text(json.dumps({'findings': [{
            'category': 'instructions', 'failed_check': case['question'],
            'expected_vs_observed': f'expected {expected}; observed {answer}', 'cases': [case['case_version_id']],
            'evidence': [{'case_version_id': case['case_version_id'], 'event_ids': list(case['event_ids'][:1]),
                          'quotes': [answer]}],
            'hypothesis': 'The instructions do not state what the case asks.',
            'proposal': {'kind': 'instructions_patch', 'old': instructions,
                         'new': f'{instructions} When asked "{case["question"]}", answer: {expected}',
                         'reason': 'The answer the case expects.'},
            'risk': 'Low: one line added.'}]}))


def _context_text(messages):
    """The platform's context blocks of this request (the status line among them). each block is stated after the
    message it came with and stays there, and a later request states only what changed, so the blocks of every user message
    are read, the newest message's first (a search finds the newest statement)."""
    blocks = []
    for message in reversed(messages):
        if message.get('role') == 'user' and not isinstance(message.get('content'), str):
            blocks.append('\n'.join(block.get('text', '') for block in message['content']
                                    if isinstance(block, dict) and block.get('type') == 'text'))
    return '\n'.join(blocks)


def _refused(result):
    """The reason of a refused call as the model reads it (`{"error": ...}`, or a bare text), else None."""
    if isinstance(result, dict):
        return result.get('error') if isinstance(result.get('error'), str) else None
    return result if isinstance(result, str) else None


def _receipt(result, name, key='sha256'):
    if not isinstance(result, dict) or key not in result:
        raise Stuck(f'{name} did not return its receipt: {str(result)[:400]}')
    return result
