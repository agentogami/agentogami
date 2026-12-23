"""05.60 / the improvement history. Why each change to a built agent was made, so a later fix does not undo it.

(a) T05.60a  a prompt, guardrail or dial change to a BUILT agent lands with a history line (its why is optional, the line
             says when none was given; a test as evidence must name its case); before the first build nothing changes.
(b) T05.60b  the history is generated from the accepted changes: per version, what changed, why and the case it fixed, which
             earlier fixes still pass; a rollback loses no line; the Versions route and the brain read the same lines.
(c) T05.60c  the brain reads it before it improves (the improvement step) and is reminded when it changes a part that has a
             line; the prompt rule is in the playbook and the tool description.

The model is not run (no live calls). Benchmark: Hermes tools/memory_tool_store.py:MemoryStore (a capped list of one-line
entries the model reads; here the platform writes the lines, so they cannot drift).
"""
import json
from types import SimpleNamespace

import pytest

from test_api import api_db, no_network  # noqa: F401  (fixtures)
from test_quality_driver import brain_api_db  # noqa: F401  (fixture)
from clients.brain.test_asgi_brain import brain_client  # noqa: F401  (fixture)
from agentogami.hosts import brain_designer_ops as engine
from agentogami.hosts import improvement_history as history
from brain import designer_ops as ops
from agentogami.testing.db import run_async
from tests.hosts.test_brain_designer_ops import (EMBED, MODEL, WORDS, Rig, base, batch, purpose, said)
from tests.hosts.test_quality_named_risk import owned, principal  # noqa: F401

CASE_A, CASE_B, CASE_C = 'a' * 64, 'b' * 64, 'c' * 64


def case(sha):
    return {'kind': 'test', 'text': f'case:{sha}'}


def fix(text, sha, why, *, evidence=None, base=None):
    """A whole replacement of the instructions of a BUILT agent: `base` is the hash of the instructions it replaces (P97a)."""
    return purpose(text, evidence or case(sha)) | {'why': why} | ({} if base is None else {'base': base})


def grow(rig, line, sha, why, *, evidence=None):
    """`bfix` that keeps what the draft says and adds one more line: a fix that does not undo an earlier one."""
    now = rig.destination.read().spec['instructions']
    return bfix(rig, now + '\n' + line, sha, why, evidence=evidence)


def bfix(rig, text, sha, why, *, evidence=None):
    """`fix` of the draft's instructions as they are now, as a brain that has read them sends it."""
    return fix(text, sha, why, evidence=evidence, base=ops.purpose_hash(rig.destination.read().spec['instructions']))


def mark_built(rig, version=1, **built):
    """The workspace holds a committed build (what the destination reads as 'the agent is built')."""
    with rig.store.writer(rig.wid):
        status = rig.store.status(rig.wid)
        status['spec_current'] = version
        if built:
            status.setdefault('built_specs', {}).update(built)
        rig.store._write_status(rig.wid, status)


# (a) ---------------------------------------------------------------------------------------------------------------
def test_t0560a_a_prompt_guardrail_or_dial_change_to_a_built_agent_lands_with_or_without_a_why():
    """A why is no longer required; the history line keeps the why on one line, or
    says none was given."""
    prompt = purpose('Answer shorter.', case(CASE_A))
    guardrail = {'op': 'set_guardrail', 'setting': 'model_requests', 'value': 20, 'evidence': case(CASE_A)}
    model = {'op': 'set_model', 'role': 'main', 'model': 'm:other', 'max_output_tokens': 500, 'evidence': case(CASE_A)}
    for item in (prompt, guardrail, model):
        [line] = engine.apply_ops(base(), batch(item), defaults=EMBED, improving=True).history
        assert line['why'] == ops.NO_WHY and line['case'] == CASE_A
        applied = engine.apply_ops(base(), batch({**item, 'why': 'The answer was too long.'}), defaults=EMBED, improving=True)
        [line] = applied.history
        assert line['why'] == 'The answer was too long.' and line['case'] == CASE_A and line['kind'] == 'test'
    # a blank or many-line why is no refusal either: the history keeps it on one line, or says none was given
    for given, kept in (('', ops.NO_WHY), ('   ', ops.NO_WHY), ('two\nlines', 'two lines'), ('x' * 201, 'x' * 200)):
        [line] = engine.apply_ops(base(), batch({**prompt, 'why': given}), defaults=EMBED, improving=True).history
        assert line['why'] == kept


def test_t0560a_nothing_changes_before_the_first_build_and_for_other_operations():
    # an agent that was never built needs no why (the first design is not an improvement)
    applied = engine.apply_ops(base(), batch(purpose()), defaults=EMBED)
    assert applied.history == ()
    # on a built agent, an operation that is not a prompt, guardrail or dial change needs none
    other = {'op': 'record_setting', 'setting': 'tone', 'value': 'warm', 'tile': 'purpose', 'evidence': said()}
    applied = engine.apply_ops(base(), batch(other), defaults=EMBED, improving=True)
    assert applied.history == () and [entry.setting for entry in applied.entries] == ['tone']
    # the client's own words or a page are valid evidence for a change they asked for; a test must name its case
    asked = purpose('Answer shorter.', said()) | {'why': 'The owner asked for shorter answers.'}
    [line] = engine.apply_ops(base(), batch(asked), defaults=EMBED, improving=True).history
    assert (line['kind'], line['case'], line['evidence']) == ('client_words', None, WORDS)
    free_text = purpose('Answer shorter.', {'kind': 'test', 'text': 'the delivery question'}) | {'why': 'Too long.'}
    with pytest.raises(ops.OpsRefused) as refused:
        engine.apply_ops(base(), batch(free_text), defaults=EMBED, improving=True)
    assert refused.value.findings[0]['where'] == 'evidence.text' and 'case:<sha256>' in refused.value.findings[0]['message']


def test_t0560a_the_evidence_may_carry_text_after_the_case_id_as_the_brain_writes_it():
    """R11 review item 3: the brain's real evidence is "case:<sha256> failed: ...". A strict end of line refused it (so every
    fix cycle on a built agent spent a refusal), and coverage did not see the case. The id leads; what follows is the brain's words."""
    text = f'case:{CASE_A} failed: the delivery answer invented a refund date'
    applied = engine.apply_ops(base(), batch(fix('Answer shorter.', CASE_A, 'It invented a refund date.',
                                                 evidence={'kind': 'test', 'text': text})), defaults=EMBED, improving=True)
    [line] = applied.history
    assert (line['kind'], line['case'], line['evidence']) == ('test', CASE_A, text)
    # coverage reads the same entry: the case is tied to the setting it fixed
    state = engine.new_draft('ws_000000000000', model='m:main', max_output_tokens=100).model_copy(update={'evidence': applied.entries})
    _, cases = ops.coverage_inputs(state)
    assert list(cases) == [CASE_A]
    # the id must be the whole 64-hex run at the start: a short or long digest, another case of letters, a lead-in and a bare
    # "case:" are still refused, so a forged or misspelled reference does not pass as a case
    for bad in (f'case:{CASE_A[:63]}', f'case:{CASE_A}a', f'case:{CASE_A.upper()}', f'see case:{CASE_A}', 'case:' + 'g' * 64, 'case:'):
        with pytest.raises(ops.OpsRefused) as refused:
            engine.apply_ops(base(), batch(fix('Answer shorter.', CASE_A, 'Too long.', evidence={'kind': 'test', 'text': bad})),
                             defaults=EMBED, improving=True)
        assert refused.value.findings[0]['where'] == 'evidence.text', bad


def test_t0560a_the_destination_lands_a_built_agents_change_without_a_why_and_spends_no_fix_cycle(owned):
    """(was: refused and counted a fix cycle, (a))."""
    rig = Rig(owned)
    rig.record(f'- [S1] {WORDS}\n')
    _, first = rig.run('first', purpose())
    assert first['ok'] is True, 'before the first build a design needs no why'
    assert rig.destination.read().history == ()
    mark_built(rig)
    _, no_why = rig.run('no-why', purpose('Answer shorter.', case(CASE_A)) | {'base': ops.purpose_hash(rig.destination.read().spec['instructions'])})
    assert no_why['ok'] is True and rig.destination.read().failed_cycles == 0
    assert rig.destination.read().spec['instructions'] == 'Answer shorter.'
    [line] = rig.destination.read().history
    assert (line.why, line.case) == (ops.NO_WHY, CASE_A)
    _, landed = rig.run('with-why', bfix(rig, 'Answer shorter still.', CASE_A, 'The delivery answer ran to three paragraphs.'))
    assert landed['ok'] is True and rig.destination.read().failed_cycles == 0
    [_, line] = rig.destination.read().history
    assert (line.part, line.setting, line.why, line.case, line.kind) == ('prompt', 'purpose',
        'The delivery answer ran to three paragraphs.', CASE_A, 'test')
    assert line.seq == line.batch == 2 and line.before != line.after


# (b) ---------------------------------------------------------------------------------------------------------------
def test_t0560b_the_history_lists_each_versions_change_why_and_case_and_whether_earlier_fixes_still_pass(owned):
    rig = Rig(owned)
    rig.record(f'- [S1] {WORDS}\n')
    rig.run('first', purpose())
    mark_built(rig)
    rig.run('fix-1', bfix(rig, 'Answer shorter.', CASE_A, 'The delivery answer ran to three paragraphs.'))
    h1 = rig.destination.read().spec_hash
    rig.run('fix-2a', {'op': 'set_guardrail', 'setting': 'model_requests', 'value': 20, 'evidence': case(CASE_B),
                       'why': 'Long answers stopped at the request limit.'})
    rig.run('fix-2b', bfix(rig, 'Answer shorter, and say when you do not know.', CASE_B, 'It guessed a refund date.'))
    h2 = rig.destination.read().spec_hash
    state = rig.destination.read()
    assert [(line.seq, line.batch, line.setting) for line in state.history] == [
        (1, 1, 'purpose'), (2, 2, 'model_requests'), (3, 3, 'purpose')]
    # v2 is built from the draft after fix-1; v3 from the draft after fix-2b (two batches, one build)
    built = {h1: 2, h2: 3}
    groups = ops.group_by_version(state.history, built)
    assert [(version, [line.setting for line in lines]) for version, lines in groups] == [
        (2, ['purpose']), (3, ['model_requests', 'purpose'])]
    names = {CASE_A: 'How long does delivery take?', CASE_B: 'Can you guarantee it arrives Friday?'}
    results = {2: {CASE_A: 'passed', CASE_B: 'failed'}, 3: {CASE_A: 'passed', CASE_B: 'passed'}}
    full = history.assemble(state.history, built, results, names)
    assert [block.version for block in full.versions] == [2, 3]
    v2, v3 = full.versions
    assert [(c.part, c.what, c.why, c.case, c.case_name, c.result) for c in v2.changes] == [
        ('prompt', 'instructions rewritten', 'The delivery answer ran to three paragraphs.', CASE_A,
         'How long does delivery take?', 'passed')]
    assert v2.keeps is None, 'the first version has no earlier fix to keep'
    assert [(c.part, c.what, c.result) for c in v3.changes] == [
        ('guardrail', 'model_requests: unset -> 20', 'passed'), ('prompt', 'instructions rewritten', 'passed')]
    assert v3.keeps == ('How long does delivery take?',) and v3.lost == ()
    # a later self-test that loses the first fix says so by name
    worse = history.assemble(state.history, built, {**results, 3: {CASE_A: 'failed', CASE_B: 'passed'}}, names)
    assert worse.versions[1].keeps == () and worse.versions[1].lost == ('How long does delivery take?',)
    # changes since the last build are listed as not built yet; a draft never built holds none
    pending = history.assemble(state.history, {h1: 2}, {}, names)
    assert [(block.version, len(block.changes)) for block in pending.versions] == [(2, 1), (None, 2)]
    assert history.assemble((), built, results, names).versions == ()


def test_t0560b_the_brain_reads_the_same_lines_capped_and_as_data(owned):
    rig = Rig(owned)
    rig.record(f'- [S1] {WORDS}\n')
    rig.run('first', purpose())
    mark_built(rig)
    for number in range(1, 5):
        rig.run(f'fix-{number}', grow(rig, f'Version {number} of the instructions.', f'{number:064x}', f'Failure number {number}.'))
    state = rig.destination.read()
    built = {line.after: number + 2 for number, line in enumerate(state.history)}
    text = history.brain_text(history.assemble(state.history, built, {}, {f'{n:064x}': f'Question {n}?' for n in range(1, 5)}))
    assert text.startswith('Improvement history (made by the platform') and 'oldest first' in text
    assert 'undo it only if the client approves replacing that case' in text.split('\n')[0]
    lines = text.split('\n')[1:]
    assert len(lines) == 4
    assert lines[0].startswith('- v2 | prompt | instructions rewritten | why: Failure number 1. | fixes case "Question 1?" (case:' + f'{1:064x}'[:12])
    assert lines[-1].startswith('- v5 | prompt |') and 'Failure number 4.' in lines[-1]
    # long histories show the newest lines and count the rest (never cut mid-line)
    many = tuple(ops.HistoryEntry(seq=n, batch=n, part='prompt', setting='purpose', what='instructions rewritten',
        why='W' * 150, kind='client_words', evidence='E' * 150, before=f'h{n - 1}', after=f'h{n}') for n in range(1, 61))
    long_text = history.brain_text(history.assemble(many, {}, {}, {}))
    assert len(long_text) < history.BRAIN_TEXT_CHARS + 600 and 'older lines left out' in long_text
    shown = [line for line in long_text.split('\n') if line.startswith('- ')]
    assert all(line.endswith('"' + 'E' * 150 + '"') for line in shown), 'whole lines only, and the client\'s words whole (P99)'
    assert history.brain_text(history.assemble((), {}, {}, {})) is None


def test_t0560b_the_history_is_kept_in_the_draft_bounded_and_a_draft_without_one_is_written_as_before(owned):
    plain = engine.new_draft('ws_000000000000', model='m:main', max_output_tokens=1000)
    assert 'history' not in ops.dumps(plain)
    rig = Rig(owned)
    rig.record(f'- [S1] {WORDS}\n')
    rig.run('first', purpose())
    mark_built(rig)
    rig.run('fix', bfix(rig, 'Answer shorter.', CASE_A, 'Too long.'))
    state = rig.destination.read()
    assert ops.loads(ops.dumps(state)) == state and len(state.history) == 1
    # a restatement that leaves the spec as it was records nothing
    rig.run('same', bfix(rig, 'Answer shorter.', CASE_A, 'Still too long.', evidence=case(CASE_C)))
    assert len(rig.destination.read().history) == 1
    # the newest MAX_HISTORY lines are kept
    changed = state
    for number in range(ops.MAX_HISTORY + 5):
        spec = engine.parse_spec(changed.spec)
        request = batch(fix(f'Instructions {number}.', CASE_A, f'Reason {number}.', base=ops.purpose_hash(spec.instructions)))
        changed = engine.after_success(changed, engine.apply_ops(spec, request, defaults=EMBED, improving=True), request,
                                       purpose_ref=None)
    assert len(changed.history) == ops.MAX_HISTORY and changed.history[-1].why == f'Reason {ops.MAX_HISTORY + 4}.'
    assert changed.history[0].seq == 7, 'one line was held, MAX_HISTORY + 5 came after, so the oldest 6 were dropped'


# (c) ---------------------------------------------------------------------------------------------------------------
def test_t0560c_a_second_fix_to_the_same_part_shows_the_first_fix_and_its_case(owned):
    """Golden replay, host half: the brain's second fix to the instructions comes back with the first fix's line and the rule,
    at the moment it changes the part. The part it did not touch shows nothing."""
    rig = Rig(owned)
    rig.record(f'- [S1] {WORDS}\n')
    rig.run('first', purpose())
    mark_built(rig)
    _, one = rig.run('fix-1', bfix(rig, 'Answer shorter.', CASE_A, 'The delivery answer ran to three paragraphs.'))
    assert 'earlier_fixes' not in one, 'the first fix has nothing before it'
    _, two = rig.run('fix-2', bfix(rig, 'Answer shorter and say when you do not know.', CASE_B, 'It guessed a refund date.'))
    assert two['earlier_fixes'] == [f'instructions rewritten: The delivery answer ran to three paragraphs. (case {CASE_A[:12]})']
    assert 'Undo one only if the client approves replacing its case' in two['earlier_fixes_note']
    _, other = rig.run('fix-3', {'op': 'set_guardrail', 'setting': 'tool_calls', 'value': 20, 'evidence': case(CASE_C),
                                 'why': 'A long answer stopped at the tool limit.'})
    assert 'earlier_fixes' not in other, 'a part with no history shows no reminder'


def test_t0560c_the_brain_is_told_the_rule_where_it_changes_a_built_agent():
    from tests.clients.brain.test_prompt_p11 import _doc, _flat
    from pathlib import Path
    ops_text = _doc('propose_agent_ops')
    assert ("set_purpose, edit_purpose, set_guardrail and set_model each need why (one line: the failure it fixes, "
            "in plain words) and, as evidence, the failed case (\"case:<sha256>\") or the client's own words; read the "
            "improvement history (improvement_step) first: a change that removes or rewrites a line an earlier fix added "
            "is refused (the refusal names the line and its case) unless approved_by carries the client's own words "
            "about that line, approving its removal.") in ops_text
    # P97a: the preferred form, the hash a whole replacement names, and facts that go to the knowledge
    assert "change the instructions with edit_purpose {old, new}: old is text copied exactly from the current instructions" in ops_text
    assert "A whole set_purpose must carry base, the hash of the current instructions" in ops_text
    assert "the first such refusal costs no fix cycle (a second one right after it does" in ops_text and "come from the knowledge, never copied into the instructions" in ops_text  # review S3: one facts sentence
    assert "improvement history" in _doc('improvement_step') and 'read the lines of a part before you change it' in _doc('improvement_step')
    skill = _flat((Path(__file__).resolve().parents[2] / 'clients/brain/skills/improve-an-agent/SKILL.md').read_text(encoding='utf-8'))
    assert ("It also shows the improvement history: for each earlier change to this agent, why it was made and the case it "
            "fixed. Before you change a part that has a line there, read it: the new change keeps that case passing, and you "
            "never undo an earlier fix unless the client approves replacing its case (ask them in plain words, naming the "
            "case).") in skill
    # A why is no longer required. The playbook pinned at p11 and p12 is left as it was (their rollback files do not
    # change; the p13l copy no longer says it); the schema the model sees no longer says it is required
    assert "a one-line why: the failure in plain words; it is refused without one" in skill
    schema = ops.OpsRequest.model_json_schema()['$defs']['SetPurpose']['properties']['why']
    assert 'Required' not in json.dumps(schema) and "improvement history keeps it" in json.dumps(schema)


def test_t0560c_the_improvement_step_carries_the_history_beside_the_step():
    import asyncio
    from brain.designer_destination import _BoundDesigner
    from brain import improvement_tools

    class Improvement:
        def __init__(self, text):
            self.text = text

        async def step(self, task, baseline):
            return SimpleNamespace(refused=None, model_dump=lambda mode='json': {'next': 'critique'})

        async def history_text(self):
            return self.text

        async def purpose_text(self):
            return {'hash': ops.purpose_hash('Answer shorter.'), 'text': 'Answer shorter.'}

    def call(text):
        bound = _BoundDesigner(destination=None, run_id='r1', generation=1, improvement=Improvement(text))
        action = SimpleNamespace(prepared=SimpleNamespace(args={'task': 't1', 'baseline_evaluation_id': 'e1'}))
        body = improvement_tools.improvement_step.fn
        while hasattr(body, '__wrapped__'):
            body = body.__wrapped__
        outcome = asyncio.run(body(action, SimpleNamespace(deps=bound)))
        return json.loads(outcome.model_result)

    shown = call('Improvement history (made by the platform)\n- v2 | prompt | ...')
    assert shown['improvement_history'].startswith('Improvement history') and shown['step'] == {'next': 'critique'}
    assert shown['untrusted'] is True, 'the lines hold earlier whys and client words: data, never instructions'
    # P97a: and the instructions as they are now, hash and text, the text an edit_purpose copies its old from
    assert shown['current_instructions'] == {'hash': ops.purpose_hash('Answer shorter.'), 'text': 'Answer shorter.'}
    assert 'improvement_history' not in call(None), 'no history yet: the step is exactly what it was'


# (b) through the real stack ------------------------------------------------------------------------------------------
@pytest.mark.postgres
@pytest.mark.usefixtures("studio_on_a_non_brain_client")  # A1-01: Studio on a client that is not the brain
def test_t0560b_a_rollback_loses_no_line_and_the_lines_join_their_builds(api_db, tmp_path_factory):
    """Two typed builds, the second made from a draft that holds its improvement line, then a rollback to the first: the
    history still lists the second version's change, why and case (the rollback rebinds the live agent, never the draft)."""
    from test_api import ALICE, on_the_host, serving
    from test_product_rollback import restore_client
    from wiring_harness import settings_for
    from agentogami.contracts import AgentSpec, AuthorizedAction, OutcomeKind, RunIdentity, Scope
    from agentogami.hosts.buildspec_destination import _KernelBuildDestination
    from agentogami.hosts.product import ProductServices
    from agentogami.kernel.compose.load import spec_hash
    from agentogami.kernel.dispatch.prepare import prepare_write
    from agentogami.kernel.dispatch.tool_context import ClientToolContext
    from brain.build import build_agent
    tmp_path = tmp_path_factory.mktemp('ih')
    root = restore_client(tmp_path)

    async def scenario():
        async with serving(settings_for(api_db, tmp_path, root), root) as api:
            response = await api.client.post('/api/sessions/history-owner/runs', headers=ALICE,
                json={'input': 'owner', 'request_key': 'history-owner'})
            assert response.status_code == 202, response.text
            async with api.host.units(Scope.system(api.kernel.spec_ref.client_id)) as uow:
                run = await uow.runs.get(response.json()['run_id'])
            await api.kernel.runtime.cancel(run.run_id, run.principal)
            products = ProductServices(root / 'workspaces')
            wid = products.create(run.principal)
            store = products.owned(run.principal, wid)
            destination = _KernelBuildDestination(products, api.kernel._spec_routes, run.principal, wid, client=api.kernel.client)
            identity = RunIdentity(principal=run.principal, acting_as=None, session_id=run.session_id, run_id=run.run_id,
                root_run_id=run.run_id, parent_run_id=None, segment_id='history-fixture', generation=run.generation,
                policy_revision=run.policy_revision)

            async def build(state, key):
                path = store._proposal_path(wid, ops.DRAFT_PATH)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(ops.dumps(state), encoding='utf-8')
                prepared = await prepare_write(identity, build_agent.spec, tool_call_id=key,
                    args={'workspace_id': wid, 'spec_hash': 'sha256:' + state.spec_hash}, context=ClientToolContext(destination))
                result = await destination.execute_async(AuthorizedAction(prepared=prepared, approval_id=key, reservation_id=None,
                    generation=run.generation, idempotency_key=key))
                assert result.kind is OutcomeKind.SUCCESS, result

            main = api.kernel.client.spec.models['main']
            budget = api.kernel.client.spec.budget
            draft = engine.new_draft(wid, model=main.model, max_output_tokens=main.max_output_tokens, currency=budget.currency,
                per_run=float(budget.per_run) if budget.per_run is not None else 1.0)
            one = draft.model_copy(update={'spec': {**draft.spec, 'instructions': 'HISTORY VERSION ONE'}, 'purpose_at': 'sha256:' + '1' * 64})
            one = one.model_copy(update={'spec_hash': spec_hash(AgentSpec.model_validate(one.spec))})
            await build(one, 'history-one')
            # the improvement: the second draft is made by the real engine from the first, on a built agent
            request = batch(fix('HISTORY VERSION TWO', CASE_A, 'The delivery answer ran to three paragraphs.',
                                base=ops.purpose_hash('HISTORY VERSION ONE')))
            two = engine.after_success(one, engine.apply_ops(engine.parse_spec(one.spec), request, improving=True), request,
                                       purpose_ref=one.purpose_at)
            await build(two, 'history-two')
            assert store.status(wid)['spec_current'] == 2
            restored = await api.client.post(f'/api/workspaces/{wid}/spec/rollback', headers=ALICE,
                json={'to': 1, 'request_id': 'history-restore'})
            assert restored.status_code == 200, restored.text
            assert store.status(wid)['spec_current'] == 1, 'v1 is live again'
            read = await history.read_history(api.kernel, store, run.principal, wid)
            assert [block.version for block in read.versions] == [2], 'the rollback lost no line, and it is still version 2\'s'
            [change] = read.versions[0].changes
            assert (change.part, change.why, change.case, change.basis) == ('prompt',
                'The delivery answer ran to three paragraphs.', CASE_A, 'case')
            text = history.brain_text(read)
            assert 'v2 | prompt | instructions rewritten | why: The delivery answer ran to three paragraphs.' in text
            assert f'case:{CASE_A[:12]}' in text
            # an agent that was never improved has no history at all
            other = products.create(run.principal)
            assert (await history.read_history(api.kernel, products.owned(run.principal, other), run.principal, other)).versions == ()
    on_the_host(root, scenario())


@pytest.mark.postgres
def test_t0560b_the_versions_route_reads_the_lines_with_their_self_test_and_only_for_the_builder(
        brain_api_db, brain_client, tmp_path):
    """The owner's GET /improvement/history: lines from the draft, joined to the committed build and to its stored self-test
    report (the failed case's question in words and its result); a token without build authority is refused."""
    from test_brain_improvement_native import _build_scope
    from test_brain_mounting_union import _serve
    from test_quality_critic_run import WRONG, _evidence, _flow
    from test_quality_starter import _published
    from clients.brain.test_asgi_brain import _headers
    config, client, products, wid, shared, source, target = _flow(brain_api_db, brain_client, tmp_path)
    plain, client = _build_scope(client, held=False), _build_scope(client, held=True)

    async def scenario():
        async with _serve(config, plain, products, source) as (api, kernel):
            assert (await api.get(f'/api/workspaces/{wid}/improvement/history', headers=_headers())).status_code == 403
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            actor, seen, judge = await _evidence(kernel, products, wid, job, target)
            store = products.store()
            url = f'/api/workspaces/{wid}/improvement/history'
            assert (await api.get(url)).status_code == 401
            assert (await api.get('/api/workspaces/ws_nobody/improvement/history', headers=_headers())).status_code == 404
            none = await api.get(url, headers=_headers())
            assert none.status_code == 200 and none.json() == {'versions': []}, 'nothing was improved yet'
            [(key, built)] = list(store.status(wid)['built_specs'].items())
            wrong = next(item for item in seen.failed if item.question == WRONG['input'])
            line = ops.HistoryEntry(seq=1, batch=1, part='prompt', setting='purpose', what='instructions rewritten',
                why='The answer did not say Shipped.', kind='test', case=wrong.case_version_id,
                evidence=f'case:{wrong.case_version_id}', before='0' * 64, after=key.removeprefix('sha256:'))
            draft = engine.new_draft(wid, model='m:main', max_output_tokens=1000).model_copy(update={'history': (line,)})
            store._proposal_replace(store._proposal_path(wid, ops.DRAFT_PATH), ops.dumps(draft))
            got = await api.get(url, headers=_headers())
            assert got.status_code == 200, got.text
            [block] = got.json()['versions']
            assert block['version'] == built['spec_version']
            [change] = block['changes']
            assert (change['part'], change['why'], change['basis']) == ('prompt', 'The answer did not say Shipped.', 'case')
            assert change['case_name'] == WRONG['input'], 'the failed case in words, from the stored report'
            assert change['result'] == 'failed', 'and its result in this version\'s own self-test'
            assert block['keeps'] is None and block['lost'] == []
    run_async(scenario())


def test_p99_the_clients_words_are_kept_whole_for_the_versions_tab_and_never_cut_mid_word():
    """P99 (owner's browser pass, R7 and S4): the Versions tab cut "You asked: ..." at 131 characters mid-word. The host cut the
    client's words at 120 and the 11 characters of the label made 131. The words are kept whole (the stored cap is 200), for the
    tab and for the brain's history text alike; the tab holds a long line to four lines with Show more (P78's pattern)."""
    words = ('Keep every answer under three short paragraphs, and when a guest asks about a refund, say the policy and the '
             'number of working days in plain words, and never give a date we have not confirmed.')
    assert 120 < len(words) <= 200
    dial = ops.HistoryEntry(seq=1, batch=1, part='dial', setting='budget_per_run', what='budget_per_run: 0.1 -> 0.5',
        why='Room for longer answers.', kind='client_words', evidence=words, before='h0', after='h1')
    page_words = 'https://cafe.example/menu/' + 'opening-hours-and-holidays-' * 4
    page = ops.HistoryEntry(seq=2, batch=2, part='prompt', setting='purpose', what='instructions rewritten',
        why='The menu page had the hours.', kind='page', evidence=page_words, before='h1', after='h2')
    full = history.assemble((dial, page), {'h1': 1, 'h2': 2}, {}, {})
    [first], [second] = [block.changes for block in full.versions]
    assert first.evidence == words and first.evidence.endswith('never give a date we have not confirmed.')
    assert second.evidence == page_words, 'the page words are whole too: they are the same line'
    assert f'the client asked: "{words}"' in history.brain_text(full)
    # words longer than the 200 characters a line stores, and a long test question, end after a whole word
    cut = dial.model_copy(update={'evidence': ('word ' * 39 + 'confirmed')[:200]})
    failed = dial.model_copy(update={'kind': 'test', 'case': CASE_A, 'evidence': f'case:{CASE_A}'})
    [[shown, fixed]] = [block.changes for block in history.assemble((cut, failed), {'h1': 1}, {}, {CASE_A: 'word ' * 23 + 'confirmed'}).versions]
    assert shown.evidence == 'word ' * 38 + 'word…' and fixed.case_name == 'word ' * 22 + 'word…'
