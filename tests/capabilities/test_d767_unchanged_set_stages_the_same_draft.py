"""An unchanged exam staged again is the same draft, whatever the newest report says.

The live rows: versions 06b37ff1 (build 2's first set) and 18ae9175 (the "change" the client was asked to approve) hold the SAME ten
cases; only the order of the five platform-written client-request cases differs. The staging appends the cases it carries from the
current set in the order the host ranks them (`quality_carry.carried_cases`: failed in the newest self-test first, then cited, then
the client's and safety ones), so a new report reordered them, the draft's sha256 and its version changed, and run_exam asked for the
client's card for a set nobody had changed. Now the cases the platform adds (client-request cases, carried earlier cases) are
appended in one canonical order (by case id); the ranking still decides which carried cases fit in a full set. Pure: the store is the
p97f fake (no database, no model).
"""
import asyncio

from agentogami.capabilities.quality.models import digest
from agentogami.capabilities.quality.service import ChangeCarry, QualityService
from tests.capabilities.test_d638_client_request_staging import Writer, platform_case
from tests.capabilities.test_p97f_comparable_evaluations import action, dumped, questions


def _staged(store, cases):
    payload = {'cases': [item.model_dump(mode='json') for item in cases], 'settings': {}}
    outcome = asyncio.run(QualityService(store).stage(action(payload)))
    [row] = store.tx.drafts.values()
    return outcome.model_result, row


def test_the_same_cases_carried_in_another_rank_order_stage_the_same_draft():
    requests = [platform_case(f'Here is the transcript from the call with customer {n}.') for n in range(5)]
    carried = [*dumped(7, 8, 9)]   # earlier cases the brain's file no longer lists: carried as regression cases
    current = [*requests, *carried]
    ranked_after_report_1 = current
    ranked_after_report_2 = [*reversed(requests), *reversed(carried)]   # the newest report failed other cases: another rank
    first, row_1 = _staged(Writer([], earlier=ChangeCarry(ranked_after_report_1)), questions(1, 2))
    second, row_2 = _staged(Writer([], earlier=ChangeCarry(ranked_after_report_2)), questions(1, 2))
    assert first['sha256'] == second['sha256'], 'the same cases are the same draft: no card for a set nobody changed'
    held = [item['input'] for item in row_1['payload']['cases']]
    assert held[:2] == ['Question 1', 'Question 2'], "the brain's own cases first, in its order"
    assert sorted(digest(item) for item in row_1['payload']['cases'][2:]) == sorted(digest(item) for item in current)
    assert first['client_request_cases']['in_draft'] == 5 and first['regression_cases']['kept_from_earlier_sets'] == 3


def test_a_case_that_really_changed_is_still_another_draft():
    """The attack the canonical order must not open: a changed case is never read as the same set."""
    requests = [platform_case(f'Here is the transcript from the call with customer {n}.') for n in range(2)]
    same, _ = _staged(Writer([], earlier=ChangeCarry(requests)), questions(1, 2))
    changed, _ = _staged(Writer([], earlier=ChangeCarry(requests)), questions(1, 3))
    assert same['sha256'] != changed['sha256']
