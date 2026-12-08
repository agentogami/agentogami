"""P116 (owner request 2026-10-23; quality.md §4 "Proportionate self-test", T04.98k): the re-check of a rebuild that only adds
knowledge, as pure rules. The host (`hosts/quality_recheck.py`) decides whether a self-test may be a re-check and freezes the
chosen cases in the evaluation claim; nothing here reads a store, and the brain chooses nothing.

G3 run 11: 9 documents handed over one at a time made 8 builds, each self-tested on its whole set (19 cases growing to 51, about
USD 1 each). Under the default standard rigour, a build that differs from the eligible build it replaced only by ADDED sources
runs every safety case (never sampled), every case with no stored result, every case whose newest result is not a pass, every
case that names an added source, and a rotating sample of the rest. Anything else is the whole set.

Benchmark: hermes-agent@0a374d16 .github/actions/detect-changes/action.yml (only the CI lanes a change can affect run, and every
lane runs when the diff cannot be computed): the same rule here, per eval case, with "when unsure, the whole set".
"""
from __future__ import annotations

import copy
import hashlib
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, model_validator

from .models import Frozen, Name, Text, digest

RECHECK_SAMPLE_CASES = 8   # NET-NEW (docs/REFERENCE-PARAMETERS.md, "Proportionate self-test"): about one safety pack's size
MAX_CONSECUTIVE_RECHECKS = 2   # NET-NEW (docs/REFERENCE-PARAMETERS.md): bounds how long a passing case can go un-run; the rotating sample alone is probabilistic
MIN_NAME = 4               # NET-NEW: a source name or stem shorter than this names nothing (no match on "a" or "faq")
MIN_SCHEDULE = 7           # a shorter re-check is the whole set (EvaluationClaim.schedule's lower bound until lowered it to 1)


class Recheck(Frozen):
    """The re-check an evaluation claim names (its frozen schedule is then a part of the set): the eligible report of the build
    it replaced, the sources this build added, and how many of the set's cases it did not run again."""
    # 'instructions_changed' is the focused re-check of an instructions-only rebuild (`select_focused`): it never makes Go
    # live eligible (reporting.rollup), and names no source
    reason: Literal['knowledge_added', 'instructions_changed'] = 'knowledge_added'
    basis_evaluation_id: Name
    basis_spec_hash: Name
    added_sources: tuple[Text, ...] = Field(default=(), max_length=100)
    not_rerun: int = Field(ge=1)

    @model_validator(mode='after')
    def sources_of_the_reason(self):
        if (self.reason == 'knowledge_added') != bool(self.added_sources):
            raise ValueError('a knowledge re-check names its added sources, a focused one none')
        return self

    @property
    def focused(self) -> bool:
        return self.reason == 'instructions_changed'


def _sources(spec):
    retrieval = ((spec or {}).get('capabilities') or {}).get('retrieval')
    return None if not isinstance(retrieval, dict) else retrieval.get('sources')


def listed_sources(spec) -> tuple[str, ...]:
    """The sources a compiled spec lists in `retrieval.sources` (none when it lists none)."""
    listed = _sources(spec)
    return tuple(listed) if isinstance(listed, list) else ()


def _rest(spec):
    rest = copy.deepcopy(dict(spec))
    rest.pop('version', None)
    retrieval = (rest.get('capabilities') or {}).get('retrieval')
    if isinstance(retrieval, dict):
        retrieval.pop('sources', None)
    return rest


def added_sources(before: dict, after: dict) -> tuple[str, ...] | None:
    """The sources `after` adds to `before`'s `retrieval.sources`, when adding them is the ONLY difference of the two compiled
    specs (their version names aside); else None. A removed source, any other change, or a list where there was none (no list
    is the whole workspace for an internal agent, a list is a narrowing) is not a knowledge addition."""
    old, new = _sources(before), _sources(after)
    if not isinstance(old, list) or not isinstance(new, list) or _rest(before) != _rest(after):
        return None
    if set(old) - set(new):
        return None
    known = set(old)
    added = tuple(source for source in new if source not in known)
    return added or None


def instructions_only(before: dict, after: dict) -> bool:
    """Whether `after` differs from `before` only in its instructions (their version names aside)."""
    if not isinstance(before, dict) or not isinstance(after, dict):
        return False
    old, new = dict(before), dict(after)
    for spec in (old, new):
        spec.pop('version', None)
    if old.get('instructions') == new.get('instructions'):
        return False
    old.pop('instructions', None)
    new.pop('instructions', None)
    return old == new


def select_focused(scheduled, *, safety_ids, results, named):
    """The cases a focused re-check runs, in the set's order, or None when that is the whole set: every safety case, every
    case whose newest result is not a pass (or that never ran), and every rule case (`trials.repeated_case`) whose id the edit's
    evidence names (`named`). Each runs once (the claim marks none repeated)."""
    from .trials import repeated_case
    chosen = [case for case in scheduled if digest(case) in safety_ids or case.source == 'safety'
              or results.get(digest(case)) != 'passed' or (digest(case) in named and repeated_case(case))]
    if not chosen or len(chosen) >= len(scheduled):
        return None
    return chosen


def _forms(name: str) -> set[str]:
    """The ways a case may name a source: its whole name, its last path segment and that segment without its extension."""
    name = name.strip().casefold()
    path = urlsplit(name).path if '://' in name else name
    last = path.rstrip('/').rsplit('/', 1)[-1]
    stem = last.rsplit('.', 1)[0] if '.' in last else last
    return {form for form in (name, last, stem) if len(form) >= MIN_NAME}


def names_source(case, names) -> bool:
    """Whether a case's input, scripted turns, provenance or expected result names one of `names` (case-insensitive)."""
    from .models import canonical
    text = ' '.join((case.input, *case.turns, case.provenance,
                     canonical(case.expected.model_dump(mode='json')).decode('utf-8'))).casefold()
    return any(form in text for name in names for form in _forms(name))


def select_recheck(scheduled, *, safety_ids, results, added_names, spec_hash, sample=RECHECK_SAMPLE_CASES):
    """The cases a re-check runs, in the set's order, or None when that would not be smaller than `scheduled` (or shorter than
    a claim's schedule may be): then the whole set runs.

    `safety_ids` are the platform pack's case digests; `results` maps a case digest to its newest stored result (absent: never
    run); `spec_hash` seeds the rotating sample, so one build always samples the same cases and the next build others."""
    keep, rest = set(), []
    for case in scheduled:
        cid = digest(case)
        if (cid in safety_ids or case.source == 'safety' or results.get(cid) != 'passed'
                or names_source(case, added_names)):
            keep.add(cid)
        else:
            rest.append(cid)
    rest.sort(key=lambda cid: hashlib.sha256(f'{spec_hash}:{cid}'.encode('utf-8')).hexdigest())
    keep.update(rest[:max(0, sample)])
    chosen = [case for case in scheduled if digest(case) in keep]
    if len(chosen) >= len(scheduled) or len(chosen) < MIN_SCHEDULE:
        return None
    return chosen


__all__ = ['MAX_CONSECUTIVE_RECHECKS', 'MIN_SCHEDULE', 'RECHECK_SAMPLE_CASES', 'Recheck', 'added_sources', 'instructions_only',
           'listed_sources', 'names_source', 'select_focused', 'select_recheck']
