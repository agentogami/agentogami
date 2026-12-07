"""Build list item 3 (docs/use-cases/BRAIN-VISION-GAPS.md, "The same failure three times: change the way, or say it plainly"),
offline on a real workspace store: the guards that remember ACROSS turns.

* the same failure three times since the last reset (item 2's groups; for the generic code `refused`, the same detail too) is
  one group of the attempts record (removed the Next move that named it);
* the 3rd identical call (same tool, same argument hash) after 2 refusals for the same reason (the 5th after 4 under )
  is refused by the brain guard before its body runs, with a
  named reason that says what lifts it, and the refusal is recorded; a changed call runs; a new build, new client material or a
  success of the tool lifts it; a new client message alone does not (the owner's answer to open question 2).
The journey through dispatch is tests/hosts/test_loop_guard_journey.py.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from agentogami.api import EffectClass, NEVER, ToolSpec, tool
from agentogami.contracts import OutcomeKind, Principal, PrincipalKind, ToolOutcome
from agentogami.hosts import attempts as host_attempts
from agentogami.hosts.product import ProductServices
from brain import attempts as ba
from brain import guards


def _who(subject="u1"):
    return Principal(client_id="c1", tenant_id="t1", subject_id=subject, kind=PrincipalKind.USER,
                     scopes=frozenset({"tools.read"}))


@pytest.fixture
def workspace(tmp_path):
    products = ProductServices(tmp_path / "workspaces")
    wid = products.create(_who())
    return products, products.owned(_who(), wid), wid


@pytest.fixture(autouse=True)
def _clean():
    guards._TURNS.clear()
    host_attempts._OPEN.clear()
    yield
    guards._TURNS.clear()


NOT_IN_TREE = json.dumps({"ok": False, "error": "notes/x.md is not a file of the project tree"})


def _probe(name, answer, ran):
    """A guarded read whose body answers `answer(args)` and counts each run of the body in `ran`."""
    from pydantic import BaseModel, ConfigDict

    class Args(BaseModel):
        model_config = ConfigDict(extra="allow")

    @tool(ToolSpec(name=name, version="1", input_model=Args, scopes=("tools.read",), effect=EffectClass.READ, approval=NEVER))
    async def run(action, ctx):
        ran.append(dict(action.prepared.args))
        return answer(dict(action.prepared.args))
    return guards.guarded(run)


def _act(run, n, args):
    return SimpleNamespace(prepared=SimpleNamespace(call_key=(run, f"call-{n}"), tool="t", args=args),
                           idempotency_key=f"op-{run}-{n}", generation=0)


def _call(binding, store, wid, run, n, args, resets=None):
    deps = SimpleNamespace(attempts=host_attempts.recorder(store, wid, run, resets=resets))
    return asyncio.run(binding.fn(_act(run, n, args), SimpleNamespace(deps=deps)))


def _refusing(args):
    return ToolOutcome.no_effect_failure(model_result=NOT_IN_TREE) if args.get("path") == "notes/x.md" else \
        ToolOutcome.success(model_result=json.dumps({"ok": True, "path": args.get("path")}))


def _groups(products, wid, *, builds=(), turns=None):
    stored, _ = host_attempts.store_attempts(products, _who(), wid)
    return ba.group_attempts(stored, builds=builds, turns=turns)



# --------------------------------------------------------------------------------------------------------------------------- #
# the exact-call refusal
# --------------------------------------------------------------------------------------------------------------------------- #
def test_the_third_identical_call_is_refused_before_it_runs_and_recorded_and_a_changed_call_runs(workspace):
    products, store, wid = workspace
    ran = []
    binding = _probe("project_read", _refusing, ran)
    for n in range(1, 3):
        assert _call(binding, store, wid, f"run-{n}", 1, {"path": "notes/x.md"}).kind is OutcomeKind.NO_EFFECT_FAILURE
    assert len(ran) == 2, "two identical refused calls both ran"
    fifth = _call(binding, store, wid, "run-3", 1, {"path": "notes/x.md"})
    assert len(ran) == 2, "the third identical call never reached the body"
    assert fifth.kind is OutcomeKind.NO_EFFECT_FAILURE
    body = json.loads(fifth.model_result)
    print("\nREPEATED-CALL:", body["reason"])
    assert body["error"] == guards.REPEATED_CALL
    assert "refused 2 times for the same reason" in body["reason"] and "a new build, new client material" in body["reason"]
    assert "a call with other arguments is not refused" in body["reason"], "the reason says what lifts it"
    rows, _ = host_attempts.read_attempts(store, wid)
    assert [(r["code"], r["run_id"]) for r in rows][-1] == (guards.REPEATED_CALL, "run-3"), "the refusal is recorded"
    assert len({r["call"] for r in rows}) == 1
    # a later turn, still the same exact call: still refused (a new message alone lifts nothing)
    assert json.loads(_call(binding, store, wid, "run-4", 1, {"path": "notes/x.md"}).model_result)["error"] == guards.REPEATED_CALL
    assert len(ran) == 2
    # a changed call runs (other arguments: its own count, from zero)
    changed = _call(binding, store, wid, "run-4", 2, {"path": "notes/x.md", "from": 2})
    assert len(ran) == 3 and json.loads(changed.model_result)["error"] != guards.REPEATED_CALL
    # and a success of the tool (the client asked for something else) resets the tool's counts, as item 2's groups
    assert _call(binding, store, wid, "run-5", 1, {"path": "PROJECT.md"}).kind is OutcomeKind.SUCCESS
    assert _call(binding, store, wid, "run-5", 2, {"path": "notes/x.md"}).kind is OutcomeKind.NO_EFFECT_FAILURE
    assert len(ran) == 5, "after the tool's success the same call runs again, counted from one"


def test_a_new_build_or_new_client_material_lifts_the_refusal(workspace):
    products, store, wid = workspace
    ran = []
    binding = _probe("try_named_query", lambda args: ToolOutcome.no_effect_failure(
        model_result=json.dumps({"ok": False, "error": "read_failed"})), ran)
    for n in range(1, 3):
        _call(binding, store, wid, f"run-{n}", 1, {"name": "orders"})
    assert json.loads(_call(binding, store, wid, "run-3", 1, {"name": "orders"}).model_result)["error"] == guards.REPEATED_CALL
    assert len(ran) == 2
    later = host_attempts._now()   # a build or a ready source after the refusals: the host's reset time

    async def resets():
        return later
    _call(binding, store, wid, "run-4", 1, {"name": "orders"}, resets=resets)
    assert len(ran) == 3, "after a new build or new material the same call runs again"

    async def broken():
        raise RuntimeError("records unreadable")
    host_attempts._OPEN.clear()
    _call(binding, store, wid, "run-5", 1, {"name": "orders"}, resets=resets)
    assert len(ran) == 4, "one refusal since the reset: the call still runs"
    refused = _call(binding, store, wid, "run-6", 1, {"name": "orders"}, resets=broken)
    assert len(ran) == 4 and json.loads(refused.model_result)["error"] == guards.REPEATED_CALL, \
        "an unreadable reset time never grants the call: every refusal since the tool's last success counts"


def test_the_refusal_only_refuses_a_write_that_never_landed(workspace):
    """A write tool's refused call wrote nothing; a write whose destination holds a record of it (a replay after a lost response) is
    answered by its body, never turned into a refusal that says nothing happened (guards.py, pre-intent and post-intent)."""
    from pydantic import BaseModel, ConfigDict
    products, store, wid = workspace
    ran, known = [], set()

    class Args(BaseModel):
        model_config = ConfigDict(extra="allow")

    @tool(ToolSpec(name="propose_agent_ops", version="1", input_model=Args, scopes=("tools.read",), effect=EffectClass.WRITE_RECONCILABLE,
                   approval=NEVER))
    async def run(action, ctx):
        ran.append(action.idempotency_key)
        return ToolOutcome.success(model_result=json.dumps({"ok": False, "refusals": [{"rule": "purpose", "message": "no S1"}]}))
    binding = guards.guarded(run, replay=lambda action, ctx: action.idempotency_key in known)
    for n in range(1, 3):
        _call(binding, store, wid, f"run-{n}", 1, {"ops": [1]})
    assert json.loads(_call(binding, store, wid, "run-3", 1, {"ops": [1]}).model_result)["error"] == guards.REPEATED_CALL
    known.add("op-run-4-1")
    _call(binding, store, wid, "run-4", 1, {"ops": [1]})
    assert ran[-1] == "op-run-4-1" and len(ran) == 3, "a write its destination knows is answered by the body"
    unprobed = guards.guarded(run)
    _call(unprobed, store, wid, "run-5", 1, {"ops": [1]})
    assert len(ran) == 4, "a write tool without a replay probe is never refused for a repeat (as for the call budget)"


def test_without_a_recorder_or_outside_dispatch_nothing_is_refused(workspace):
    _, store, wid = workspace
    ran = []
    binding = _probe("project_read", _refusing, ran)
    for n in range(7):
        asyncio.run(binding.fn(_act(f"run-{n}", 1, {"path": "notes/x.md"}), SimpleNamespace(deps=None)))
    assert len(ran) == 7


def test_the_call_hash_is_the_tool_and_its_canonical_arguments():
    from types import MappingProxyType
    assert ba.call_hash("t", {"a": 1, "b": [1, {"c": 2}]}) == ba.call_hash("t", MappingProxyType({"b": (1, MappingProxyType({"c": 2})),
                                                                                                  "a": 1}))
    assert ba.call_hash("t", {"a": 1}) != ba.call_hash("u", {"a": 1}) != ba.call_hash("t", {"a": 2})
    assert len(ba.call_hash("t", {})) == 16


def test_the_counts_follow_their_sources():
    from agentogami.kernel.budget.progress import NOTICE_AT, STOP_AT
    # The exact call is refused from its 3rd send, opencode's doom-loop threshold, the same source as REPEAT_TIMES (it was
    # the kernel's STOP_AT, 5, under the live uc08 loop sent six refused tries three rounds over)
    assert ba.REPEAT_TIMES == NOTICE_AT == guards.CALL_REPEATS == 3 and STOP_AT == 5


# ---- W3 (batch 3): a repeat is counted across model responses, never between the parallel calls of one ---------------------------

def test_parallel_refused_calls_of_one_response_count_once_and_three_separate_steps_still_trip_the_rule(workspace):
    """One model response may hold several identical calls (live N3: four parallel record_needs). They are one attempt: G4 adds no
    "the same refusal was repeated" stop between them, and 's count of the exact call counts their step once. The same call
    refused in separate model responses (steps) is still refused the third time, before it runs."""
    products, store, wid = workspace
    ran = []
    binding = _probe("project_read", _refusing, ran)
    run = "run-w3"
    deps = SimpleNamespace(attempts=host_attempts.recorder(store, wid, run))
    host_attempts.note_step(run, 0)      # the host's per-request read: the first model response of this run

    async def parallel():
        return await asyncio.gather(*(binding.fn(_act(run, n, {"path": "notes/x.md"}), SimpleNamespace(deps=deps))
                                      for n in range(1, 5)))
    outcomes = asyncio.run(parallel())
    assert len(ran) == 4 and all(outcome.kind is OutcomeKind.NO_EFFECT_FAILURE for outcome in outcomes)
    assert not any(guards.REPEATED in outcome.model_result for outcome in outcomes), "siblings of one response are not repeats"
    call = ba.call_hash("project_read", {"path": "notes/x.md"})
    assert asyncio.run(deps.attempts.refused_before("project_read", call)) == 1, "one response, one attempt"
    host_attempts.note_step(run, 1)      # a second response, one identical call: two steps in all
    outcome = asyncio.run(binding.fn(_act(run, 11, {"path": "notes/x.md"}), SimpleNamespace(deps=deps)))
    assert json.loads(outcome.model_result)["error"] != guards.REPEATED_CALL
    assert guards.REPEATED in outcome.model_result, "a later response repeating the refusal gets G4's stop"
    assert len(ran) == 5
    host_attempts.note_step(run, 2)      # the third response
    third = asyncio.run(binding.fn(_act(run, 20, {"path": "notes/x.md"}), SimpleNamespace(deps=deps)))
    assert json.loads(third.model_result)["error"] == guards.REPEATED_CALL and len(ran) == 5, "refused before it ran"


# --------------------------------------------------------------------------------------------------------------------------- #
# A refused try sent again round after round
# --------------------------------------------------------------------------------------------------------------------------- #
def _not_dedicated(args):
    """A try_named_query-shaped refusal: it names its trial receipt and the client's step by its stable code."""
    return ToolOutcome.success(model_result=json.dumps({
        "ok": False, "stage": "declaration", "code": "not_dedicated", "rows_read": False,
        "problems": ["That connection is not marked as belonging only to this client"],
        "receipt": {"id": "tr_" + "a" * 12, "cite_as": "evidence of a tried line"}}))


def _cards(holder):
    async def state():
        return holder["state"]
    return state


def _try(binding, store, wid, run, args, holder):
    deps = SimpleNamespace(attempts=host_attempts.recorder(store, wid, run, state=_cards(holder)))
    return asyncio.run(binding.fn(_act(run, 1, args), SimpleNamespace(deps=deps)))


def test_a_try_refused_twice_for_the_same_reason_is_not_sent_a_third_time_after_a_new_client_message(workspace):
    """The live loop: each round came after a new client message, with the same arguments and the same refusal. The try's result
    names its receipt, so before it was never counted and the exact-call guard never fired. Now the third send is refused
    before the body runs, by the named reason that says what lifts it, and nothing of the database is touched."""
    products, store, wid = workspace
    ran, holder = [], {"state": "0" * 16}
    binding = _probe("try_named_query", _not_dedicated, ran)
    args = {"credential": "reporting_db", "sql": "SELECT region, sum(total) FROM orders GROUP BY region"}
    for run in ("run-1", "run-2"):   # a new client message between the rounds: a new run each time
        assert json.loads(_try(binding, store, wid, run, args, holder).model_result)["code"] == "not_dedicated"
    third = _try(binding, store, wid, "run-3", args, holder)
    body = json.loads(third.model_result)
    assert third.kind is OutcomeKind.NO_EFFECT_FAILURE and body["error"] == guards.REPEATED_CALL, body
    assert "connection card" in body["reason"] and "a new message alone does not lift it" in body["reason"]
    assert len(ran) == 2, "the third identical send never reached the body"
    # the receipt is the try's attempt: the counting rows never make a second group of their own
    assert [(group.tool, group.code) for group in _groups(products, wid) if group.code == "not_dedicated"] == []
    # other arguments are another call
    assert json.loads(_try(binding, store, wid, "run-4", {**args, "sql": "SELECT 1"}, holder).model_result)["code"] == "not_dedicated"


def test_a_tick_on_the_card_lets_the_same_try_run_again_at_once(workspace):
    """The other direction: in the live run the try succeeded at once after the client ticked the box. A change of the client's
    connection cards (here their digest moves) lifts the count, so the same call runs; refused again under the new state, it
    counts again from there."""
    products, store, wid = workspace
    ran, holder = [], {"state": "0" * 16}
    binding = _probe("try_named_query", _not_dedicated, ran)
    args = {"credential": "reporting_db", "sql": "SELECT region FROM regions"}
    for run in ("run-1", "run-2"):
        _try(binding, store, wid, run, args, holder)
    holder["state"] = "1" * 16   # the client ticked "This database belongs only to this client"
    assert json.loads(_try(binding, store, wid, "run-3", args, holder).model_result).get("error") != guards.REPEATED_CALL
    assert len(ran) == 3


def test_two_refusals_for_different_reasons_do_not_stop_the_third_send(workspace):
    products, store, wid = workspace
    ran, holder = [], {"state": "0" * 16}
    reasons = iter(("busy", "not_dedicated", "not_dedicated"))

    def answer(args):
        return ToolOutcome.no_effect_failure(model_result=json.dumps({"ok": False, "code": next(reasons)}))
    binding = _probe("try_named_query", answer, ran)
    for run in ("run-1", "run-2", "run-3"):
        _try(binding, store, wid, run, {"credential": "db", "sql": "SELECT 1"}, holder)
    assert len(ran) == 3, "busy once and not_dedicated once are not the same reason twice"


def test_the_card_state_moves_when_the_client_ticks_the_box_and_holds_nothing_secret():
    """`card_state` is what the guard compares: the cards' own listing (no value), digested. Ticking the box moves it; a card
    unchanged keeps it; the digest carries no part of the listing."""
    card = {"ref": "reporting_db", "kind": "postgresql", "revision": 2, "dedicated": False, "dedicated_mark": 0,
            "last_test": "ok", "last_tested_at": "2026-11-21T07:40:00+00:00", "entered_by": "owner",
            "destination": {"host": "db.example.com", "port": 5432}}

    class Cards:
        def __init__(self, *cards):
            self.cards = list(cards)

        async def list(self, principal):
            return self.cards
    before = asyncio.run(host_attempts.card_state(Cards(card), _who()))
    assert before == asyncio.run(host_attempts.card_state(Cards(dict(card)), _who())) and len(before) == 16
    ticked = asyncio.run(host_attempts.card_state(Cards({**card, "dedicated": True, "dedicated_mark": 1}), _who()))
    assert ticked != before
    assert "db.example.com" not in before and "reporting" not in before
