"""BF.1 (brain-first-studio §3.2, §4 BF.1; design §5 I4, §7.1 step 3, §9.1): a host-narrowed start.

`Runtime._start_authenticated(..., _narrow=Limits)` applies `RunScope.narrow(limits=...)` to the deployment's root scope in
the unit that admits the run, so the stored scope and the root-run budget row carry the narrower limits. A narrowing that
would raise any limit is `AuthorityWidening`, and nothing is written: no run, no request reservation, no budget row.
"""
from __future__ import annotations

import pytest
from runtime_harness import LIMITS, Ports, RuntimeDb, make_runtime, principal

from agentogami.contracts import AuthorityWidening, GuardViolation, Limits

pytestmark = pytest.mark.postgres

HOME = Limits(model_requests=6, tool_calls=8, active_time_s=LIMITS.active_time_s, policy_denials=LIMITS.policy_denials,
              spend=1_000_000)


def narrowed(db: RuntimeDb, who, session_id, key, narrow, *, text='how are my agents?'):
    return db.run(lambda engine: make_runtime(engine, Ports())._start_authenticated(
        who, session_id, text, key, False, mode='chat', _narrow=narrow))


def test_t_bf1_a_narrowed_start_stores_the_narrow_scope_and_budget_row(runtime_db: RuntimeDb) -> None:
    who, session_id = principal(runtime_db.new_id('user')), runtime_db.new_id('home')
    run_id = narrowed(runtime_db, who, session_id, 'n-1', HOME)
    row = runtime_db.run_row(run_id)
    assert row['scope']['limits'] == HOME.model_dump(mode='json') and row['mode'] == 'chat'
    [budget] = runtime_db.rows('budget_scopes', 'key = :k', {'k': run_id})
    assert (budget['allowance'], budget['max_model_requests'], budget['max_tool_calls']) == (1_000_000, 6, 8)
    # T-BF1h at the kernel: a replay is the same run, and its stored scope is not narrowed again
    assert narrowed(runtime_db, who, session_id, 'n-1', HOME) == run_id
    assert len(runtime_db.rows('runs', 'session_id = :s', {'s': session_id})) == 1


def test_t_bf1d_a_widening_narrow_raises_and_stores_nothing(runtime_db: RuntimeDb) -> None:
    """Attack: a narrow that raises the spend (or any limit) above the root scope's is refused whole (I4)."""
    who, session_id = principal(runtime_db.new_id('user')), runtime_db.new_id('home')
    before = runtime_db.snapshot()
    for wider in (HOME.model_copy(update={'spend': LIMITS.spend + 1}),
                  HOME.model_copy(update={'model_requests': LIMITS.model_requests + 1}),
                  HOME.model_copy(update={'active_time_s': LIMITS.active_time_s * 2})):
        with pytest.raises(AuthorityWidening):
            narrowed(runtime_db, who, session_id, 'w-1', Limits.model_validate(wider.model_dump()))
    assert runtime_db.snapshot() == before, 'no run, no request reservation, no budget row, no event'
    # the same key is still free: nothing reserved it
    assert narrowed(runtime_db, who, session_id, 'w-1', HOME)


def test_a_narrow_that_is_not_limits_or_rides_a_claim_is_refused(runtime_db: RuntimeDb) -> None:
    who, session_id = principal(runtime_db.new_id('user')), runtime_db.new_id('home')
    before = runtime_db.snapshot()
    for bad in (HOME.model_dump(), {'spend': 1}, 6):
        with pytest.raises(GuardViolation):
            narrowed(runtime_db, who, session_id, 'b-1', bad)
    assert runtime_db.snapshot() == before


def test_t_bf2_a_tool_allow_list_only_takes_tools_away(runtime_db: RuntimeDb) -> None:
    """BF.2: `_narrow_tools` keeps the root scope's tools that are on the host's list; a listed name the scope lacks is not
    added (I4)."""
    who, session_id = principal(runtime_db.new_id('user')), runtime_db.new_id('home')
    run_id = runtime_db.run(lambda engine: make_runtime(engine, Ports())._start_authenticated(
        who, session_id, 'hi', 't-1', False, mode='chat', _narrow=HOME, _narrow_tools=frozenset({'search', 'run_code'})))
    assert runtime_db.run_row(run_id)['scope']['allowed_tools'] == ['search']
    run_id = runtime_db.run(lambda engine: make_runtime(engine, Ports())._start_authenticated(
        who, runtime_db.new_id('home'), 'hi', 't-2', False, mode='chat', _narrow_tools=frozenset({'run_code'})))
    assert runtime_db.run_row(run_id)['scope']['allowed_tools'] == []
    before = runtime_db.snapshot()
    for bad in (['search'], {'search'}, frozenset({1})):
        with pytest.raises(GuardViolation):
            runtime_db.run(lambda engine: make_runtime(engine, Ports())._start_authenticated(
                who, session_id, 'hi', 't-3', False, mode='chat', _narrow_tools=bad))
    assert runtime_db.snapshot() == before
