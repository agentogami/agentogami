"""04.99 (4), (5): the improvement loop's rules, as pure functions over stored facts.

No state of its own: a round is a stored candidate (04.99 host editor, `CandidateRequest.task` names the
improvement task) and its stored 04.98 report card against the committed build. So the loop is resumable by
construction: a restarted host reads the same rows and gets the same next step, and an approved change is a
candidate row that already exists (the editor's op_id replay returns it), never a second one.

Rules (quality.md 04.99):
- A candidate is KEPT only if its card is complete, it breaks no case that passed before (`comparison.regressions
  == 0`, so a safety case that passed can never be given up; a safety failure the baseline already had may be fixed) and it beats the best kept result so far (`comparison.net_passes_shared`, the baseline
  being 0) with full passes (`comparison.net_passes`) not below the best kept candidate's (RF-04 review 2). Anything else is DROPPED with a reason; a dropped candidate is never promoted.
- At most 3 rounds. The loop stops early when a kept candidate meets every gate (`threshold_met`), when a round
  improves nothing (`no_improvement`), or when the pinned evaluation changed (`pins_changed`: a later round must not
  substitute a set or sample; a new version is a new baseline and a new task). "No improvement found" is a result.
- Rejected hypotheses stay in the notes (derived from the dropped candidates' own reasons) so the critic is told
  not to repeat them and a repeated edit is filtered out by its digest.

Ported with changes from hermes-agent@0a374d167 hermes_cli/goals.py (a bounded goal loop whose turn budget ends it)
and kanban_db_dispatch.py:_retry_status_for_run (the continue/stop decision is derived in one place from the
durable record of the last run).
"""
from __future__ import annotations

from typing import Literal

from pydantic import Field

from .candidate import CandidateOperation
from .models import Digest, Frozen, Name, Text, digest

MAX_ROUNDS = 3
Reason = Literal['not_comparable', 'incomplete', 'breaks_passing_case', 'no_improvement', 'pins_changed']
_STOPS = frozenset({'no_improvement', 'pins_changed', 'not_comparable'})
PIN_KEYS = ('scope', 'set_sha256', 'fixture_version_id', 'fixture_sha256')


class Round(Frozen):
    """One candidate of the task, in the order its operation was admitted, and its report card if evaluated."""
    candidate_id: Digest
    operations: tuple[CandidateOperation, ...]
    card: dict | None = None


class Verdict(Frozen):
    candidate_id: Digest
    kept: bool
    reason: Reason | None = None
    # the candidate's bar: the change in passes on the criteria both gradings had (the card's `net_passes_shared`; the full
    # change when the baseline was graded alike, and on a card made before RF-04 review 2)
    net_passes: int | None = None
    eligible: bool = False
    # Review RF-04 (second review, finding 2): the change in passes on the full result, as the card's totals show it
    net_full: int | None = None


class Step(Frozen):
    kind: Literal['critique', 'evaluate', 'stop']
    candidate_id: Digest | None = None
    stop: Literal['threshold_met', 'no_improvement', 'rounds_exhausted', 'pins_changed', 'not_comparable'] | None = None
    best: Digest | None = None
    rejected: tuple[Text, ...] = Field(default=(), max_length=64)

    @property
    def no_improvement_found(self) -> bool:
        return self.kind == 'stop' and self.best is None


def pins_of(card):
    return {key: card['pins'][key] for key in PIN_KEYS}


def judge(card, baseline_pins, best_net, best_full=None) -> Verdict:
    """The verdict of one evaluated candidate. Pure: the card is a stored 04.98 roll-up against the committed build.

    Review RF-04 (second review, finding 2): against a baseline graded before the tool trace, the bar (`best_net`) is the
    change on the criteria both gradings had (`net_passes_shared`), so a candidate is not ranked down by criteria the baseline
    never had; but it is kept only when its full passes (`net_passes`, the totals) are not below those of the best kept
    candidate so far (`best_full`), so a candidate that contradicts its tools more often is never chosen over one that passes
    more cases in full. Graded alike, the two numbers are one."""
    candidate = card.get('candidate_id')
    raw = card['gates']['raw']
    comparison = card['comparison']
    full = None if comparison is None else comparison['net_passes']
    net = None if comparison is None else comparison.get('net_passes_shared', full)

    def dropped(reason):
        return Verdict(candidate_id=candidate, kept=False, reason=reason, net_passes=net, eligible=False, net_full=full)
    if pins_of(card) != baseline_pins:
        return dropped('pins_changed')
    if comparison is None:
        return dropped('not_comparable')
    if not raw['complete']:
        return dropped('incomplete')
    if comparison['regressions'] + comparison.get('stopped_running', 0) > 0:   # a question it made impossible to run is no gain
        return dropped('breaks_passing_case')
    if net <= best_net or (best_full is not None and full < best_full):
        return dropped('no_improvement')
    return Verdict(candidate_id=candidate, kept=True, net_passes=net, eligible=bool(card['gates']['eligible']), net_full=full)


def verdicts(rounds, baseline_pins):
    """The verdict of every evaluated round, in order. The best kept result so far is the bar for the next."""
    best, best_full, result = 0, None, []
    for item in rounds:
        if item.card is None:
            break
        verdict = judge({**item.card, 'candidate_id': item.candidate_id}, baseline_pins, best, best_full)
        if verdict.kept:
            best, best_full = verdict.net_passes, verdict.net_full
        result.append(verdict)
    return tuple(result)


def operation_digest(operation) -> str:
    return digest(operation.model_dump(mode='json'))


def rejected_notes(rounds, found) -> tuple[str, ...]:
    """What was tried and dropped, as plain text for the critic (the operation's own reason, never a case)."""
    notes = []
    for item, verdict in zip(rounds, found):
        if verdict.kept:
            continue
        for operation in item.operations:
            notes.append(f'{operation.kind} change dropped ({verdict.reason}): {operation.reason}')
    return tuple(notes[-64:])


def fresh_operations(operations, rounds, found):
    """The operations that no dropped round already tried (same digest): a rejected hypothesis is not repeated."""
    tried = {operation_digest(op) for item, verdict in zip(rounds, found) if not verdict.kept
             for op in item.operations}
    return tuple(op for op in operations if operation_digest(op) not in tried)


def counted(rounds):
    """Only the first MAX_ROUNDS candidates of a task are rounds. A later one (made by a brain that ignored the
    cap) is outside the loop: never evaluated for it, never kept, never the best, never approvable."""
    return tuple(rounds)[:MAX_ROUNDS]


def next_step(rounds, baseline_pins) -> Step:
    """The one next step, from the stored rounds alone. The cap counts candidates, not evaluated cards."""
    rounds = counted(rounds)
    found = verdicts(rounds, baseline_pins)
    kept = [verdict for verdict in found if verdict.kept]
    best = max(kept, key=lambda verdict: verdict.net_passes).candidate_id if kept else None
    for item in rounds[len(found):]:
        if item.card is None:
            return Step(kind='evaluate', candidate_id=item.candidate_id, best=best)
    if any(verdict.eligible for verdict in kept):
        return Step(kind='stop', stop='threshold_met', best=best)
    if found and found[-1].reason in _STOPS:
        return Step(kind='stop', stop=found[-1].reason, best=best)
    if len(rounds) >= MAX_ROUNDS:
        return Step(kind='stop', stop='rounds_exhausted', best=best)
    return Step(kind='critique', best=best, rejected=rejected_notes(rounds, found))
