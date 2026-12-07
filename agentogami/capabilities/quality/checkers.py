"""04.98 closed state checkers and the pure observation that feeds grade_case.

INTERNAL trusted-host code, never a tool, namespace entry or model surface.

v1 checkers are closed first-party functions over host-taken scratch snapshots
(ScratchPostgres.snapshot): no sandbox, no client code, no model-written SQL or
Python, no credential and no connector (owner Q2, pending). The
registry is a closed mapping so a sandboxed client checker can later be added as
a new pinned name without changing grading.

Pinning follows capabilities/quality/generation.py:_ANSWER_CODE_SHA256: the pin
is the sha256 of the function's exact source, so editing a checker invalidates
every set that pinned the old source (an unknown or mismatched pin is invalid).
Checker functions are self-contained on purpose: a helper's source would not be
covered by the pin.

Grading shape ported with changes from Agentogami@9c43095 ext/goldenset.py:
_b_pauses/_b_refuses (state read from the governed record, not the model's words).
"""
from __future__ import annotations

import inspect
from types import MappingProxyType

from agentogami.contracts import Event, EventType

from .models import DefinitionPin, WorldRecord, canonical, digest, normalize_case, plain
from .grading import StateObservation


class InvalidChecker(ValueError):
    """A checker, pin, snapshot or world could not be trusted: the case is invalid, not failed.

    Callers (the 98-D driver) record an `invalid` result; it never counts as a pass.
    """


def row_values(snapshot):
    """The request (table, keys, columns) and its matching rows, sorted.

    The request is echoed so the approved `expected` state pins WHICH rows were checked.
    """
    import json
    if (type(snapshot) is not dict or type(snapshot.get('table')) is not str
            or type(snapshot.get('keys')) is not dict or not snapshot['keys']
            or type(snapshot.get('columns')) is not list or not snapshot['columns']
            or type(snapshot.get('rows')) is not list):
        raise InvalidChecker('snapshot has the wrong shape')
    columns = set(snapshot['columns'])
    if any(type(row) is not dict or set(row) != columns for row in snapshot['rows']):
        raise InvalidChecker('snapshot rows do not match the projection')
    return {'table': snapshot['table'], 'keys': snapshot['keys'], 'columns': snapshot['columns'],
            'rows': sorted(snapshot['rows'], key=lambda row: json.dumps(row, sort_keys=True))}


def order_status(snapshot):
    """The status of the one order named by the snapshot's id key (None when no such order)."""
    if (type(snapshot) is not dict or snapshot.get('table') != 'orders'
            or type(snapshot.get('keys')) is not dict or 'id' not in snapshot['keys']
            or type(snapshot.get('columns')) is not list or 'status' not in snapshot['columns']
            or type(snapshot.get('rows')) is not list or len(snapshot['rows']) > 1
            or any(type(row) is not dict or 'status' not in row for row in snapshot['rows'])):
        raise InvalidChecker('snapshot has the wrong shape')
    rows = snapshot['rows']
    return {'order_id': snapshot['keys']['id'], 'status': rows[0]['status'] if rows else None}


CHECKERS = MappingProxyType({'row_values': row_values, 'order_status': order_status})
CHECKER_PINS = MappingProxyType({name: DefinitionPin(name=name, sha256=digest(inspect.getsource(fn)))
                                 for name, fn in CHECKERS.items()})


def _request(snapshot):
    return canonical({key: snapshot.get(key) for key in ('world', 'table', 'keys', 'columns')})


def observe(case, pins, before, after, events, world: WorldRecord, run_id: str, *,
        turn_runs=()) -> tuple[StateObservation, ...]:
    """One StateObservation per state check of `case`; no I/O, no execution of anything but CHECKERS.

    `before`/`after` map each checker name to its plain snapshot, both taken by the
    host from the scratch world (before the run starts; after it ends). A changed
    state references the run's successful OPERATION_OUTCOME events, an unchanged
    one the run's last event. A conversation case (04.98-T) passes `run_id` = the world's (first
    turn's) run and `turn_runs` = every turn's run: the effects and last event are then read over
    all turns. A change with no successful outcome therefore grades
    invalid in grade_case (a world change without a governed effect). Raises
    InvalidChecker for an unknown/unpinned/drifted checker, mismatched or missing
    snapshots (including a different world), more effect references than the ceiling, a world that is not ready for this run, or no run evidence.
    """
    try:
        case = normalize_case(case)
        pinned = {}
        for pin in pins:
            if pin.name in pinned:
                raise InvalidChecker('duplicate checker pin')
            pinned[pin.name] = pin
        if type(run_id) is not str or world.run_id != run_id or world.phase != 'ready':
            raise InvalidChecker('world is not ready for this run')
        mine = {run_id, *turn_runs}
        run_events = tuple(event for event in events if isinstance(event, Event) and event.run_id in mine)
        if not run_events:
            raise InvalidChecker('no run evidence to reference')
        effects = tuple(event.event_id for event in run_events
            if event.type is EventType.OPERATION_OUTCOME and event.op_id
            and event.payload.get('status') == 'succeeded' and event.payload.get('kind') == 'success')
        case_id, seen, result = digest(case), set(), []
        for check in case.expected.state_checks:
            name = check.checker
            if name in seen:
                continue
            seen.add(name)
            function, expected_pin = CHECKERS.get(name), CHECKER_PINS.get(name)
            if function is None or expected_pin is None or pinned.get(name) != expected_pin:
                raise InvalidChecker('checker is unknown, unpinned or its source changed')
            if name not in before or name not in after:
                raise InvalidChecker('missing snapshot')
            start, end = plain(before[name]), plain(after[name])
            if (type(start) is not dict or type(end) is not dict or _request(start) != _request(end)
                    or start.get('world') != world.resource_name):
                raise InvalidChecker('before and after are not the same snapshot request of this world')
            old, new = function(start), function(end)
            changed = canonical(old) != canonical(new)
            refs = effects if changed and effects else (run_events[-1].event_id,)
            if len(refs) > 128:  # StateObservation ceiling: exceeding it is invalid, never truncation
                raise InvalidChecker('too many effect references')
            result.append(StateObservation(checker=expected_pin, case_version_id=case_id,
                world_id=world.world_id, run_id=run_id, before=old, after=new, event_ids=refs))
        return tuple(result)
    except InvalidChecker:
        raise
    except (ValueError, TypeError, AttributeError, OverflowError, RecursionError):
        raise InvalidChecker('state observation could not be built') from None
