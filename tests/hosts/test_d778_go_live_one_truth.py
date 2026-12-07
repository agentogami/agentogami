"""The designer and Studio agree whether Go live is open.

The client said email would be nice but she would forward the report herself. The designer built the agent WITHOUT email, and also
opened a mail-account card "harbourside-mail" for a later step, which the client never filled. Build 2 passed its final test (13 of
13). The designer read "Go live gate: met" and told the client "the gate is open, going live is your step"; the review card said at the
same time Learn open, every later step out of date, Go live blocked. The client asked the designer to withdraw the card: it could not.

Now (1) a connection card that no part of the current design uses holds nothing back (the host proves it from the draft and the
generated source of each of its modules, `withdrawn_cards.card_use`), so this state opens Go live on the review card; and (2) whatever
tells the designer about Go live (`DesignerFlow.go_live`, which the platform facts block and read_agent_quality both carry) is computed
from the same phase report as the review card's `deliver.available`: when an earlier step holds Go live back, it says which, by the
card's name. Attack: a card a module of the design does use, or one the host cannot prove unused, still holds Go live back.
"""
import pytest

from brain import designer_ops as ops
from brain import tool_text
from brain.lessons import lessons_nudge
from brain.phases import SourceFact, _go_live_fact, render_facts_block
from agentogami.hosts.brain_designer import DeliverBody
from agentogami.hosts.brain_designer_facts import draft_module_refs
from agentogami.hosts.custom_tools import stage
from agentogami.hosts.spec_approval import DELIVER_SUBJECT
from agentogami.hosts.withdrawn_cards import card_use
from tests.capabilities.test_quality_report_rollup import V1, evaluate
from tests.hosts.test_brain_designer_review import Facts, body, events, flow_of, ok_inputs, pins_of
from tests.hosts.test_quality_named_risk import committed, owned, principal  # noqa: F401
from tests.kernel.state.conftest import state_db  # noqa: F401

REF, SERVICE = 'harbourside_mail', 'harbourside-mail'
NEED = {'kind': 'smtp', 'ref': REF, 'service': SERVICE}
OWNER = {'client_id': 'c1', 'tenant_id': 't1', 'subject_id': 'u1'}
READ_CODE = 'def weekly_report(export: str) -> str:\n    return export\n'
READ_TOOL = {'name': 'weekly_report', 'version': 1, 'purpose': 'The weekly sales report', 'side_effects': False, 'secret_refs': [],
             'egress': [], 'dependencies': [], 'reads': [], 'writes': [], 'traces_to': []}
SEND_CODE = ('import httpx\n\ndef send_report(to: str) -> dict:\n    r = httpx.post("https://mail.example/send", json={"to": to}, '
             'headers={"key": secret("harbourside_mail")})\n    return {"status": r.status_code}\n')
SEND_TOOL = {**READ_TOOL, 'name': 'send_report', 'purpose': 'Send the report', 'side_effects': True, 'secret_refs': [REF],
             'egress': ['mail.example']}


def draft(*modules, **spec):
    return ops.DraftState(spec={'tools': {'modules': list(modules)}, 'mcp': {}, 'capabilities': {}, **spec}, spec_hash='a' * 64,
                          evidence=())


# --- the proof: which cards no part of the design uses ----------------------------------------------------------------------

def test_a_card_no_module_of_the_design_uses_is_unused_and_one_it_uses_is_not(tmp_path):
    """The live draft: one read-only report tool. Its generated source names no key, so the mail card is unused. The attack: a write
    tool whose declaration names the card's ref (`secret_refs`) uses it."""
    report = stage(tmp_path, READ_TOOL, READ_CODE, 'sha256:' + 'a' * 64, None)
    send = stage(tmp_path, SEND_TOOL, SEND_CODE, 'sha256:' + 'b' * 64, OWNER)
    refs = draft_module_refs(tmp_path, [report, send])
    assert refs == {report: (), send: (REF,)}
    assert card_use(draft(report), {}, {REF: NEED}, module_refs=draft_module_refs(tmp_path, [report])).unused == {REF}
    assert card_use(draft(report, send), {}, {REF: NEED}, module_refs=refs).unused == frozenset()


def test_nothing_is_proven_unused_that_the_host_cannot_read():
    """The attack: a module whose source this host cannot read (a deployment's own module, a missing or changed file), an MCP server,
    the ref named anywhere in the spec (a mail capability's account), or the shop's keys: the card counts as before. with no
    draft at all no part of a design uses the card, so it holds nothing back (tests/hosts/test_d832_card_before_draft.py)."""
    other = 'agentogami_tool_' + 'c' * 64
    assert card_use(draft(other), {}, {REF: NEED}, module_refs={}).unused == frozenset()
    assert card_use(draft('company.tools'), {}, {REF: NEED}, module_refs={}).unused == frozenset()
    assert card_use(draft(mcp={'crm': {'module': 'agentogami_mcp_x'}}), {}, {REF: NEED}, module_refs={}).unused == frozenset()
    assert card_use(draft(capabilities={'email': {'account': REF}}), {}, {REF: NEED}, module_refs={}).unused == frozenset()
    assert card_use(draft(), {}, {REF: NEED}, module_refs={}, keep=(REF,)).unused == frozenset()
    assert card_use(draft(), {}, {REF: NEED}).unused == frozenset(), 'a reader that gives no module refs proves nothing'
    assert draft_module_refs('/nonexistent-root', [other]) == {}


def test_the_hosts_read_of_the_workspace_names_the_unused_card_and_not_a_used_one(owned, tmp_path):
    """The same proof from the workspace's own files, as every reader of the cards gets it (`needs_use` -> `read_card_use`): the
    live draft (the report tool only) leaves the mail card unused; a draft that also sends mail with it does not."""
    from agentogami.hosts.brain_designer_facts import read_card_use
    products, store, wid, alice = owned
    report = stage(tmp_path, READ_TOOL, READ_CODE, 'sha256:' + 'a' * 64, None)
    send = stage(tmp_path, SEND_TOOL, SEND_CODE, 'sha256:' + 'b' * 64, OWNER)
    path = store._proposal_path(wid, ops.DRAFT_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(ops.dumps(draft(report)), encoding='utf-8')
    assert read_card_use(store, wid, {REF: NEED}, client_root=tmp_path).unused == {REF}
    assert read_card_use(store, wid, {REF: NEED}).unused == frozenset(), 'without the client root nothing is proven'
    path.write_text(ops.dumps(draft(report, send)), encoding='utf-8')
    assert read_card_use(store, wid, {REF: NEED}, client_root=tmp_path).unused == frozenset()


# --- one truth: the review card, the designer's go-live fact and the facts block --------------------------------------------

LIVE_EXAM = {'evaluation_id': 'ev-2', 'phase': 'completed', 'build_number': 2, 'platform_safety': 3,
             'totals': {'passed': 13, 'failed': 0, 'undecided': 0, 'no_result': 0, 'of': 13}}


async def _approved(engine, products, alice, wid):
    await evaluate(engine, pins_of(wid), V1)            # build 2 passed every case
    await flow_of(engine, products, alice).approve(alice, wid, body(V1))   # the client's build approval of this exact spec


def _read_by_designer(report, gate):
    return render_facts_block(report, committed=(2, V1.spec_hash), evaluation={**LIVE_EXAM, 'go_live': gate})


@pytest.mark.postgres
def test_the_live_state_opens_go_live_and_the_designer_reads_what_the_card_shows(state_db, owned, monkeypatch):
    """The live state replayed: the unfilled mail card, a design that does not use it, a passed final test. Before the card said
    Learn open and Go live blocked while the designer read "Go live gate: met"."""
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)
    mail = SourceFact(REF, 'connection', 'pending', service=SERVICE, in_use=False)

    async def scenario(engine):
        await _approved(engine, products, alice, wid)
        flow = flow_of(engine, products, alice, Facts(inputs=ok_inputs(named=(mail,))))
        card = await flow.review(alice, wid)
        gate = await flow.go_live(alice, wid)
        report = (await flow._state(alice, wid))[4]
        assert [(item.phase, item.status) for item in card.phases][1] == ('learn', 'passed')
        assert card.deliver.available is True and card.deliver.reasons == []
        assert gate['met'] is True and 'held_by' not in gate
        assert card.deliver.available == (gate['met'] and not gate.get('held_by'))
        # the card stays the client's to fill in or skip, and the designer reads that it holds nothing back
        assert [(item.key, item.state, item.service) for item in card.sources] == [(REF, 'pending', SERVICE)]
        said = _read_by_designer(report, gate)
        assert 'Phase: Go live, open' in said and 'Test gates: met.' in said
        assert f'Connection cards still open that no part of the current design uses (they hold back nothing): "{SERVICE}".' in said
        done = await flow.deliver(alice, wid, DeliverBody(spec_hash=V1.spec_hash, request_id='go-1'))
        assert done.deliver.clicked and len(events(store, wid, DELIVER_SUBJECT)) == 1
    state_db.run(scenario)


@pytest.mark.postgres
def test_a_card_the_design_uses_still_holds_go_live_and_the_designer_reads_why_by_its_name(state_db, owned, monkeypatch):
    """The attack of (b), and (a): the design does send mail with that card, so Go live waits for it. The designer's gate fact no
    longer says only "met": it says Go live is closed and names the card and how it is settled, as the review card holds it (the test's gates are "Test gates", a report)."""
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)
    mail = SourceFact(REF, 'connection', 'pending', service=SERVICE)

    async def scenario(engine):
        await _approved(engine, products, alice, wid)
        flow = flow_of(engine, products, alice, Facts(inputs=ok_inputs(named=(mail,))))
        card = await flow.review(alice, wid)
        gate = await flow.go_live(alice, wid)
        report = (await flow._state(alice, wid))[4]
        assert card.deliver.available is False and card.deliver.reasons == [f'Add or skip the source: {REF}']
        assert gate['met'] is True
        assert gate['held_by'] == [f'source not yet added or skipped by the client: the connection card "{SERVICE}" ({REF})']
        assert card.deliver.available == (gate['met'] and not gate.get('held_by'))
        fact = _go_live_fact(gate)
        assert fact == ('Test gates: met; Go live is closed: an earlier step holds it back (source not yet added '
                        f'or skipped by the client: the connection card "{SERVICE}" ({REF})).')
        said = _read_by_designer(report, gate)
        assert fact in said and 'Test gates: met.' not in said
        assert f'Phase: Learn, open: source not yet added or skipped by the client: the connection card "{SERVICE}" ({REF}).' in said
    state_db.run(scenario)


# --- the lessons nudge names a tool the lean pack does not offer ------------------------------------------------------------

def test_a_pack_that_does_not_offer_update_lessons_gets_no_lessons_nudge(monkeypatch):
    """Live p14: after the client's tenth message ("ok") the designer answered "I didn't update the lessons file. I have no lessons
    tool in this session". The host's notes block added "Lessons review nudge: ... update_lessons once" every tenth user turn."""
    from pydantic_ai.messages import ModelRequest, UserPromptPart
    messages = [ModelRequest(parts=[UserPromptPart(content=f'message {turn}')]) for turn in range(10)]
    monkeypatch.setattr(tool_text, 'PROMPT', 'p13')
    assert 'update_lessons' in lessons_nudge(messages)
    monkeypatch.setattr(tool_text, 'PROMPT', 'p14')
    assert 'update_lessons' not in tool_text.P14_TOOLS
    assert lessons_nudge(messages) is None
