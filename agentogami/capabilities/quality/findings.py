"""04.99 (2): the critic's typed finding. Evidence, not advice; it changes nothing.

Pure data. A finding names the failing case(s) by id, cites evidence from the stored report, files its
hypothesis under one typed category and carries one typed proposal. The output type has no field or kind
for a case, an expected result, a checker, a judge setting or a threshold, so the critic cannot even
express a protected edit (T04.95, quality.md section 4). The brain decides what to apply.

Proposal by category (a v1 candidate edits only instructions or a model role):
instructions -> InstructionsPatch (P97d: an old and a new snippet of the instructions, never the whole new text; it becomes
the candidate-editing InstructionsEdit only when it applies to the instructions the critic was shown exactly once),
model_role -> ModelRoleEdit (the shared candidate-editing type, candidate.py); knowledge_gap, tool_gap, guardrail ->
BrainProposal (text for the brain, never a candidate edit); test_looks_wrong -> ClientQuestion (a question for the client,
never a case edit).

P97d (round 14, run 6): one finding's quote that was not in its case evidence refused the WHOLE reply, and a finding that
carried the complete new instructions (about 6 KB) made three findings overrun the critic's 8,192 output tokens. Now each
finding is accepted or dropped on its own (`CriticFindings.dropped` says which and why, never with the finding's content);
only a reply that is not the document at all, or that tries to carry anything the types do not name, is refused whole.

Ported with changes from the owner's quality.md 04.99(2) finding shape; the JSON reader keeps the
unique-key rule of grading.py:parse_judge_verdict. No external code copied.
"""
from __future__ import annotations

import json
from typing import Annotated, Literal

from pydantic import AfterValidator, Field, ValidationError, model_validator

from agentogami.kernel.events.untrusted import inert_text

from .candidate import CandidateOperation, InstructionsEdit, ModelRoleEdit
from .critic import CriticEvidence
from .models import Digest, Frozen, Name, Text, canonical
from .trace import trace_texts


def _prose(value: str) -> str:
    if not value.strip():
        raise ValueError('blank text')
    return value


MIN_QUOTE = 12
Prose = Annotated[Text, AfterValidator(_prose)]
# The critic may also say the verdict looks wrong (`verdict_looks_wrong`, a VerdictFlag), that the agent varies
# between runs (`agent_variance`) or that a limit of the platform caused the miss (`platform_limit`); none of them changes a result.
Category = Literal['instructions', 'model_role', 'knowledge_gap', 'tool_gap', 'guardrail', 'test_looks_wrong',
                   'verdict_looks_wrong', 'agent_variance', 'platform_limit']


class BrainProposal(Frozen):
    kind: Literal['brain_proposal']
    summary: Prose


class ClientQuestion(Frozen):
    kind: Literal['client_question']
    question: Prose


class VerdictFlag(Frozen):
    """The critic's word that the judge's verdict on its cases looks wrong, and why. A flag changes no result, no stored
    report and no gate; it marks its cases "do not change" for the brain and may get a second look."""
    kind: Literal['verdict_flag']
    reason: Prose


PATCH_CHARS = 16000     # the instructions' own cap (brain.designer_ops.PURPOSE_CHARS): a patch may not take them past it


class InstructionsPatch(Frozen):
    """P97d: change a part of the instructions: `old` is text of them (it must occur there exactly once), `new` replaces it.
    The same exact-match patch the designer's edit_purpose takes, so the brain applies a finding as it was written."""
    kind: Literal['instructions_patch']
    old: Text
    new: Annotated[str, Field(max_length=16384)]
    reason: Prose

    @model_validator(mode='after')
    def changes_something(self):
        if self.old == self.new:
            raise ValueError('old and new are the same text')
        return self


Proposal = Annotated[InstructionsPatch | ModelRoleEdit | BrainProposal | ClientQuestion | VerdictFlag, Field(discriminator='kind')]
_PROPOSAL_FOR = {'instructions': 'instructions_patch', 'model_role': 'model_role', 'knowledge_gap': 'brain_proposal',
                 'tool_gap': 'brain_proposal', 'guardrail': 'brain_proposal', 'test_looks_wrong': 'client_question',
                 'verdict_looks_wrong': 'verdict_flag', 'agent_variance': 'brain_proposal', 'platform_limit': 'brain_proposal'}
# NET-NEW (docs/REFERENCE-PARAMETERS.md "Improvement advisor"): the most verdict flags one diagnosis keeps; more is a critic doubting
# the judge wholesale, which is a fact about the judge, not about cases
MAX_VERDICT_FLAGS = 4
FLAG_QUOTES = 'a verdict flag quotes only a document passage, a cited passage or a tool result'
FLAG_MODE = 'only a verdict of the judge can be flagged'
_MISMATCH = 'this category cannot carry that proposal'


class EvidenceRef(Frozen):
    case_version_id: Digest
    event_ids: tuple[Name, ...] = Field(default=(), max_length=32)
    quotes: tuple[Prose, ...] = Field(default=(), max_length=8)

    @model_validator(mode='after')
    def cites_something(self):
        if not self.event_ids and not self.quotes:
            raise ValueError('evidence must cite an event id or a quote')
        return self


class Finding(Frozen):
    category: Category
    failed_check: Prose
    expected_vs_observed: Prose
    cases: tuple[Digest, ...] = Field(min_length=1, max_length=32)
    evidence: tuple[EvidenceRef, ...] = Field(min_length=1, max_length=32)
    hypothesis: Prose
    proposal: Proposal
    risk: Prose

    @model_validator(mode='after')
    def grounded(self):
        if len(set(self.cases)) != len(self.cases):
            raise ValueError('duplicate case')
        if {ref.case_version_id for ref in self.evidence} != set(self.cases):
            raise ValueError('every cited case needs evidence, and evidence only for cited cases')
        if self.proposal.kind != _PROPOSAL_FOR[self.category]:
            raise ValueError(_MISMATCH)
        return self


class Dropped(Frozen):
    """A finding the check left out, and why: the sentence is fixed text, never the finding's own words."""
    about: Annotated[str, Field(max_length=120)]       # the start of its failed_check, so the reader can tell which one
    reason: Annotated[str, Field(min_length=1, max_length=300)]


# What one tool error in a failed case says. PROPOSED (docs/REFERENCE-PARAMETERS.md "Improvement
# advisor"): the findings' own bounds, 16 entries (`CriticFindings.findings`) and a line of 200 characters (quality_diagnosis.HYPOTHESIS_CHARS)
TOOL_ERRORS_MAX = 16
TOOL_ERROR_CHARS = 200
_ERROR_STATUSES = frozenset({'failed', 'uncertain', 'refused', 'denied', 'not_available'})


class ToolError(Frozen):
    """A failed case's tool call that ended in an error, read by code from the case's tool trace (the dispatch records the
    critic was shown), never from the critic's reply. `error` is the error's text from the agent's world, inert and cut."""
    case_version_id: Digest
    tool: Name
    turn: int = Field(ge=1, le=33)
    error: Annotated[str, Field(min_length=1, max_length=TOOL_ERROR_CHARS)]


class CriticFindings(Frozen):
    # An empty tuple is valid: "no improvement found" is a result (04.99 (5)).
    findings: tuple[Finding, ...] = Field(max_length=16)
    # computed by code in check_findings like `uncovered`: per failed case, its first tool call that ended in an error.
    tool_errors: tuple[ToolError, ...] = Field(default=(), max_length=TOOL_ERRORS_MAX, exclude_if=lambda value: not value)
    # P97d: the findings left out one by one. Written only when there are any, so a reply with none dumps as it always did.
    dropped: tuple[Dropped, ...] = Field(default=(), max_length=16, exclude_if=lambda value: not value)
    # computed by code in check_findings (never the critic's): the failed cases no kept finding cites, and the cases a kept
    # verdict flag marks "do not change". Written only when there are any.
    uncovered: tuple[Digest, ...] = Field(default=(), max_length=200, exclude_if=lambda value: not value)
    do_not_change: tuple[Digest, ...] = Field(default=(), max_length=200, exclude_if=lambda value: not value)


def _about(item) -> str:
    check = item.get('failed_check') if isinstance(item, dict) else None
    return ' '.join(check.split())[:120] if isinstance(check, str) else ''


def _smuggled(error: ValidationError) -> bool:
    """A finding that carries a field or a proposal kind the types do not name, or a proposal its category cannot carry: the
    reply tried to say more than a finding can, so it is refused whole (T04.95). Anything else wrong in one finding is that
    finding's own."""
    # Issue #168 step 1 (uc22 call 1: the whole reply was refused for one guardrail finding carrying an instructions patch): a
    # category that cannot carry its proposal is that finding's own fault and drops it alone (`_mismatched`); a field or a kind the
    # types do not name still refuses the whole reply.
    return any(item['type'] in ('extra_forbidden', 'union_tag_invalid') for item in error.errors(
        include_input=False, include_url=False, include_context=False))


def _mismatched(error: ValidationError) -> bool:
    return any(item['type'] == 'value_error' and _MISMATCH in str(item.get('msg')) for item in error.errors(
        include_input=False, include_url=False, include_context=False))


def _malformed(error: ValidationError) -> str:
    where = sorted({'.'.join(str(part) for part in item['loc'][:2]) or 'finding' for item in error.errors(
        include_input=False, include_url=False, include_context=False)})
    return ('malformed: ' + ', '.join(where))[:300]


def parse_findings(raw: str) -> CriticFindings:
    """Read the critic's JSON. A document that is not the findings document is one refusal (ValueError), and so is one that
    carries anything the finding types do not name. A finding that is only incomplete, vague or blank is dropped on its own."""
    try:
        if type(raw) is not str or len(raw.encode('utf-8')) > 262144:
            raise ValueError('document')

        def unique(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError('duplicate key')
                result[key] = value
            return result
        document = json.loads(raw, object_pairs_hook=unique)
        if (type(document) is not dict or set(document) != {'findings'} or type(document['findings']) is not list
                or len(document['findings']) > 16 or any(type(item) is not dict for item in document['findings'])):
            raise ValueError('document')
        kept, dropped = [], []
        for item in document['findings']:
            try:
                kept.append(Finding.model_validate_json(canonical(item)))
            except ValidationError as error:
                if _smuggled(error):
                    raise ValueError('document') from None
                dropped.append(Dropped(about=_about(item), reason=_MISMATCH if _mismatched(error) else _malformed(error)))
        return CriticFindings(findings=tuple(kept), dropped=tuple(dropped))
    except (ValueError, TypeError, OverflowError, RecursionError):
        raise ValueError('invalid critic findings') from None


UNDECIDED_ONLY_REASON = ('every case it cites is indeterminate or incomplete, so no run showed the agent failing; '
                         'an instructions patch needs a case that failed')


def _undecided_only(finding: Finding, failing: dict) -> str | None:
    """C3 (the do-not-capture list of Hermes background review, owner's spec H-7: a failure the environment caused is not a lesson):
    why an instructions patch rests on nothing, or None. Every case the finding cites was left undecided (the judge could not decide:
    indeterminate) or cut short (incomplete): the environment, not the agent, produced the outcome, so the patch would write a rule
    for a fault the instructions did not cause. An INVALID result (the test world broke) never gets here: `_unsound` refuses any
    non-question finding that cites one, naming the broken world, before this runs (`!= 'failed'` covers it only defensively). The
    brief tells the critic so; this is the code that holds when it does not. Only a patch is held back: a client question about the
    test, or a knowledge or tool proposal, may cite such a case."""
    if isinstance(finding.proposal, InstructionsPatch) and all(
            failing[case].result != 'failed' or failing[case].incomplete for case in finding.cases):
        return UNDECIDED_ONLY_REASON
    return None


def _unsound(finding: Finding, failing: dict, instructions: str | None) -> str | None:
    """Why one finding does not rest on this report, or None: a case that failed in it and evidence the critic was shown."""
    if any(case not in failing for case in finding.cases):
        return 'cites a case that did not fail in this report'
    for ref in finding.evidence:
        shown = failing[ref.case_version_id]
        events = {*shown.event_ids, *(passage.event_id for passage in shown.cited_passages)}
        # RF-04: a failed case's tool trace is evidence too (its results, tool names and arguments, as the critic was shown them)
        traced = trace_texts(shown.tool_trace) if shown.tool_trace is not None else ((), ())
        # The client's document passages for the case, and only they, the cited passages and the tool results may
        # carry a verdict flag: never the agent's own answer or the judge's reasons
        sources = (*(passage.text for passage in shown.cited_passages), *(passage.text for passage in shown.document_passages),
                   *traced[0])
        texts = (*shown.grade_reasons, *((shown.answer,) if shown.answer else ()), *sources, *traced[1])
        if isinstance(finding.proposal, VerdictFlag):
            if shown.mode != 'judge':
                return FLAG_MODE
            if not ref.quotes or any(not any(quote in text for text in sources) for quote in ref.quotes):
                return FLAG_QUOTES
        if any(event not in events for event in ref.event_ids):
            return 'cites an event that is not in its case evidence'
        if any(not any(quote in text for text in texts) for quote in ref.quotes):
            return 'quotes text that is not in its case evidence'
        # A fragment under 12 characters ("the", "Tuesday") is in nearly any text and proves nothing,
        # unless it is a whole shown text (a short answer or reason, which is its own evidence).
        if any(len(quote) < MIN_QUOTE and quote not in texts for quote in ref.quotes):
            return 'a quote is too short to be evidence'
        if shown.result == 'invalid' and finding.category != 'test_looks_wrong':
            return 'an invalid result means the test world broke; only a client question may cite it'
    undecided = _undecided_only(finding, failing)
    if undecided is not None:
        return undecided
    patch = finding.proposal
    if isinstance(patch, InstructionsPatch) and instructions is not None:
        found = instructions.count(patch.old)
        if found != 1:
            return ('its old text is not in the instructions the critic was shown' if not found
                    else f'its old text is in the instructions {found} times, not once')
        if len(instructions) - len(patch.old) + len(patch.new) > PATCH_CHARS:
            return f'the patched instructions would be over {PATCH_CHARS} characters'
    return None


def check_findings(parsed: CriticFindings, evidence: CriticEvidence, instructions: str | None = None) -> CriticFindings:
    """Every finding must rest on this report: a case that failed in it and evidence the critic was shown. P97d: a finding that
    does not is dropped (and said so in `dropped`), the others stand. With `instructions` (the text the critic was shown), an
    instructions patch must also apply to them exactly once."""
    failing = {item.case_version_id: item for item in evidence.failed}
    kept, dropped, flags = [], list(parsed.dropped), 0
    for finding in parsed.findings:
        reason = _unsound(finding, failing, instructions)
        if reason is None and isinstance(finding.proposal, VerdictFlag):
            flags += 1
            if flags > MAX_VERDICT_FLAGS:
                reason = f'more than {MAX_VERDICT_FLAGS} verdict flags in one diagnosis'
        if reason is None:
            kept.append(finding)
        else:
            dropped.append(Dropped(about=' '.join(finding.failed_check.split())[:120], reason=reason))
    # What no kept finding covers, and what a kept flag marks "do not change", decided here, never by the critic
    cited = {case for finding in kept for case in finding.cases}
    flagged = {case for finding in kept if isinstance(finding.proposal, VerdictFlag) for case in finding.cases}
    return CriticFindings(findings=tuple(kept), dropped=tuple(dropped[:16]),
                          uncovered=tuple(sorted(case for case, item in failing.items() if case not in cited and item.result == 'failed')),
                          do_not_change=tuple(sorted(flagged)), tool_errors=tool_errors(evidence))


def _error_of(step) -> str | None:
    """The error a trace step ended in, or None. By structure only (invariant 8): the call's recorded status is an error, or its
    answer is a JSON object with a non-empty `error` (Hermes's `tool_error` shape), at the top or under the tool's own `result`."""
    text = step.result
    try:
        answer = json.loads(text) if text else None
    except (ValueError, RecursionError):
        answer = None
    found = None
    for part in (answer, answer.get('result') if isinstance(answer, dict) else None):
        if isinstance(part, dict) and part.get('error') not in (None, '', False):
            message = part.get('message')
            found = ' '.join(str(item) for item in (part['error'], message) if isinstance(item, (str, int, float)) and item != '')
            break
    if found is None and step.status in _ERROR_STATUSES:
        found = text if text else f'the call ended {step.status}'
    if not found or not found.strip():
        return None
    return inert_text(' '.join(found.split()))[:TOOL_ERROR_CHARS]


def tool_errors(evidence: CriticEvidence) -> tuple[ToolError, ...]:
    """Each FAILED case's first tool call that ended in an error (`_error_of`), in the evidence's order; a case the agent
    passed, or one left undecided, gives none. At most TOOL_ERRORS_MAX."""
    found = []
    for case in evidence.failed:
        if case.result != 'failed' or case.tool_trace is None:
            continue
        for step in case.tool_trace.steps:
            error = _error_of(step)
            if error is not None:
                found.append(ToolError(case_version_id=case.case_version_id, tool=step.tool, turn=step.turn, error=error))
                break
        if len(found) == TOOL_ERRORS_MAX:
            break
    return tuple(found)


def candidate_operations(parsed: CriticFindings, instructions: str | None = None) -> tuple[CandidateOperation, ...]:
    """Only instructions and model-role proposals can ever become candidate edits. A patch becomes the instructions edit it
    makes of `instructions` (the text it was checked against); without them it is no edit."""
    found: list[CandidateOperation] = []
    for item in parsed.findings:
        proposal = item.proposal
        if isinstance(proposal, ModelRoleEdit):
            found.append(proposal)
        elif isinstance(proposal, InstructionsPatch) and instructions is not None and instructions.count(proposal.old) == 1:
            text = instructions.replace(proposal.old, proposal.new, 1)
            if text.strip() and len(text) <= 16384:
                found.append(InstructionsEdit(kind='instructions', text=text, reason=proposal.reason))
    return tuple(found)


def brain_proposals(parsed: CriticFindings) -> tuple[BrainProposal, ...]:
    return tuple(item.proposal for item in parsed.findings if isinstance(item.proposal, BrainProposal))


def verdict_flags(parsed: CriticFindings) -> tuple[Finding, ...]:
    """The kept findings that flag a verdict (each with its cases and its quoted evidence)."""
    return tuple(item for item in parsed.findings if isinstance(item.proposal, VerdictFlag))


def client_questions(parsed: CriticFindings) -> tuple[ClientQuestion, ...]:
    return tuple(item.proposal for item in parsed.findings if isinstance(item.proposal, ClientQuestion))
