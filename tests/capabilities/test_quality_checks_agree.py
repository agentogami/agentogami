"""One answer is checked until two checks agree: the pure rule (`trials.settled_check`). The host's loop is in
tests/hosts/test_quality_judge_checks_agree.py."""
import itertools

import pytest

from agentogami.capabilities.quality.evaluation import CHECKS
from agentogami.capabilities.quality.trials import settled_check

P, F, U = 'passed', 'failed', 'indeterminate'


@pytest.mark.parametrize('said,kept', [
    ([P], None), ([F], None), ([U], None),
    ([P, P], 0), ([F, F], 0), ([P, F], None), ([U, P], None), ([F, U], None),
    ([P, F, P], 0), ([P, F, F], 1), ([U, P, P], 1), ([U, F, F], 1), ([F, U, F], 0),
    ([U, U], 0),   # no agreement can come any more
    ([P, U, F], 1), ([P, F, U], 2),
])
def test_two_checks_that_agree_settle_an_answer(said, kept):
    assert settled_check(said) == kept


def test_attack_no_lone_pass_ever_settles_an_answer_and_a_pass_is_as_hard_to_get_as_a_miss():
    swap = {P: F, F: P, U: U}
    for count in range(1, CHECKS + 1):
        for said in itertools.product((P, F, U), repeat=count):
            kept = settled_check(list(said))
            assert kept == settled_check([swap[one] for one in said])
            if count == CHECKS:
                assert kept is not None, said
            if kept is not None:
                assert said[kept] == U or said.count(said[kept]) >= 2, said
