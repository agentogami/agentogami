"""04.99 triggers (T04.99g, quality.md 04.97): what a weekly refresh may recompute without asking again.

Pure. The weekly job captures a fresh approved-scope sample; this decides, per approved case, what happens to its
expected result:

- `recomputed`  a real-data case whose expected answer was COMPUTED BY CODE from a sample, whose approved question
                is unchanged and whose computation identity (the question plus the code's own digest) is exactly
                the one it was approved with. The new answer comes from the new sample by the same closed code
                (`generation.record_cases`), never from a model; the client is not asked again.
- `ask`         a real-data case whose question or computation changed, whose code identity differs, or whose
                provenance does not match any approved question: a changed definition needs approval again.
- `confirm`     an expected result a MODEL wrote (knowledge, scenario, synthetic): the client confirms it again.
- `carried`     the client's own cases (uploads, feedback) and anything the client wrote: unchanged.

Nothing here approves or publishes: a refresh creates NEW immutable provenance (a new sample version); a recomputed
case is a new case version for the new set, and the set version is still published by the existing human-approved
tools. The old versions are never edited.
"""
from __future__ import annotations

import json

from pydantic import Field

from .generation import RecordQuestion, _ANSWER_CODE_SHA256, record_cases
from .models import Frozen, Name, Text, digest, normalize_case

CLIENT_WRITTEN = frozenset({'client', 'feedback'})
MODEL_WRITTEN = frozenset({'knowledge', 'scenario', 'synthetic'})


class Refreshed(Frozen):
    previous_input: Text
    case: dict | None = None        # the recomputed case (JSON) for the new set, when recomputed
    reason: Text | None = None


class RefreshPlan(Frozen):
    carried: tuple[Text, ...] = ()
    recomputed: tuple[Refreshed, ...] = ()
    ask: tuple[Refreshed, ...] = ()
    confirm: tuple[Refreshed, ...] = ()
    safety_untouched: bool = True

    @property
    def needs_the_client(self) -> bool:
        return bool(self.ask or self.confirm)


def _oracle(case):
    try:
        found = json.loads(case.provenance)
    except (ValueError, TypeError):
        return None
    inner = found.get('origin') if isinstance(found, dict) and 'origin' in found else None
    if isinstance(inner, str):      # generate_cases wraps the record provenance: source_provenance(...)
        try:
            found = json.loads(inner)
        except (ValueError, TypeError):
            return None
    return found if isinstance(found, dict) and 'computation_sha256' in found else None


def _identity(question):
    return digest({'question': question.model_dump(mode='json'), 'code_sha256': _ANSWER_CODE_SHA256})


def refresh_plan(previous_cases, approved_questions, sample, *, source_id, tile, privacy='normal', row_cap=200):
    """Classify every previously approved case against the questions the client approved and the new sample.

    `approved_questions` are the RecordQuestion definitions the client approved (the host reads them from the
    approved definitions, never from the model); `sample` is the new capture result of the approved source.
    """
    by_identity = {_identity(question): question for question in approved_questions}
    carried, recomputed, ask, confirm = [], [], [], []
    for value in previous_cases:
        case = normalize_case(value)
        if case.source in CLIENT_WRITTEN:
            carried.append(case.input)
        elif case.source in MODEL_WRITTEN:
            confirm.append(Refreshed(previous_input=case.input, reason='a model-written expectation needs confirming again'))
        elif case.source == 'real_data':
            oracle = _oracle(case)
            question = None if oracle is None else by_identity.get(oracle.get('computation_sha256'))
            if (oracle is None or question is None or oracle.get('computation_code_sha256') != _ANSWER_CODE_SHA256
                    or question.input != case.input):
                ask.append(Refreshed(previous_input=case.input, reason='its question or computation is not the approved one'))
                continue
            [fresh] = record_cases(sample, source_id=source_id, tile=case.tile, questions=[question],
                                   privacy=case.privacy, row_cap=row_cap)
            recomputed.append(Refreshed(previous_input=case.input, case=fresh.model_dump(mode='json')))
        else:                       # safety and anything unknown never rides a refresh silently
            ask.append(Refreshed(previous_input=case.input, reason='this kind of case is not refreshed automatically'))
    return RefreshPlan(carried=tuple(carried), recomputed=tuple(recomputed), ask=tuple(ask), confirm=tuple(confirm))
