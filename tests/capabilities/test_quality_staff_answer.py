"""A self-test case may declare that staff reject the approval card its run raises (`staff_answer`, default "approve").

The case format is stored and digested (a case version's id is its digest), so the added field must leave every existing case's
bytes and digest as they were: it is dumped only when it says "reject". The answer is part of the made-up world the case
describes, never a person's decision (tests/hosts/test_http_recipe_selftest.py runs it; the served-host attack is in
tests/hosts/test_http_recipe_writes.py)."""
import pytest

from agentogami.capabilities.quality.models import canonical, digest, normalize_case
from agentogami.testing.quality import CASE as MARKED

# The shared case as it was stored before the `grounded` mark existed (that mark has its own test, test_quality_starters.py)
CASE = {key: value for key, value in MARKED.items() if key != 'grounded'}

# digest(normalize_case(CASE)) before the field existed (computed on the base commit 75fbdec0)
BEFORE = '15302af469bf0646b1931372f9c08609396487ffcfeb8e0a2fe8ffc98739c791'


def test_an_existing_case_keeps_its_bytes_and_digest_and_reads_as_approve():
    case = normalize_case(CASE)
    assert digest(case) == BEFORE
    assert 'staff_answer' not in case.model_dump(mode='json') and b'staff_answer' not in canonical(case)
    assert case.staff_answer == 'approve'
    assert digest(normalize_case({**CASE, 'staff_answer': 'approve'})) == BEFORE, 'the default spelled out is the same case'


def test_a_case_that_declares_staff_reject_is_another_case_and_keeps_its_answer():
    rejected = normalize_case({**CASE, 'staff_answer': 'reject'})
    assert rejected.staff_answer == 'reject' and digest(rejected) != BEFORE
    assert normalize_case(rejected.model_dump(mode='json')) == rejected, 'stored and read back, it is the same case'
    with pytest.raises(ValueError):
        normalize_case({**CASE, 'staff_answer': 'maybe'})
