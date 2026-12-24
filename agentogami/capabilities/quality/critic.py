"""04.99 (2): what the improvement critic may see, and the tools it may never hold.

Pure data and pure functions: no delegate, model call, store read or tool is created here. The trusted
host later reads the stored 04.98 report and the run transcripts, projects them with
`project_for_critic`, and starts the read-only child (04.60) with `strip_blocked` tools.

Visibility rule (quality.md 04.99(2) and section 4): the critic sees the failed cases, each finding
written as "expected vs observed", so a failed case shows its expected result; and "a few passing
ones with transcripts and verdicts", which carry no expected result. Held-out or otherwise withheld
cases are not shown at all, whatever their result, and the totals count only what is shown. A failed
case's expected result includes its state checks (checker name and expected world state); the checker
observations, code, judge configuration, thresholds, pins, run and world ids and the fixture never
enter the projection, which is built field by field, never by filtering.
"""
from __future__ import annotations

from collections.abc import Iterable
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_serializer

from agentogami.contracts import EffectClass
from .evaluation import EvaluationReport
from .grading import CitedPassage, DocumentPassage, without_asked_values
from .trace import ToolTrace
from .models import Answer, Behavior, Criteria, Digest, Frozen, Name, Text, canonical, digest
from .trials import confirmation_text

# Deny layer only (Hermes: DELEGATE_BLOCKED_TOOLS plus a restricted toolset). It does not list every write
# tool and must not be read as if it did: read-only comes from `critic_tools`, which keeps only READ-class
# bindings from the declared effect class, so a write tool nobody listed cannot reach the critic.
# Ported with changes from hermes-agent@0a374d167424cdc730ce9761368b62255b551e58
# tools/delegate_tool_toolsets.py:DELEGATE_BLOCKED_TOOLS (L14-22): Hermes names the five tools a child
# never gets (delegate_task, clarify, memory, send_message, cronjob_manage). Same deny list with our
# names, plus every quality authoring/evaluation tool and every tool that executes or writes.
# This is the deny layer only; the host child must also be given an explicit read-only tool list
# (Deep Agents middleware/subagents.py:_build_task_tool gives a subagent only the tools it names).
CRITIC_BLOCKED_TOOLS = frozenset({
    'delegate',                                    # no recursive delegation
    'ask_user',                                    # no user interaction (a client question is output data)
    'remember', 'forget',                          # no memory writes
    'send_message',                                # no cross-channel side effects
    'create_schedule',                             # no scheduling more work in the brain's name
    # Quality: cases, fixtures, thresholds, evaluation runs and candidates are never the critic's to touch.
    'stage_quality_set', 'approve_quality_set', 'stage_quality_fixture', 'approve_quality_fixture', 'publish_quality_change',
    'transition_quality_case', 'approve_scaffold_tool', 'propose_cases', 'edit_candidate',
    'eval_run', 'run_agent_test',
    # Known execution and write tools, named for clarity; critic_tools enforces the rule by effect class.
    'run_code', 'run_in_sandbox', 'install_packages', 'open_pr', 'propose_skill', 'test_scaffold',
    'ws_write', 'create_task', 'revise_task', 'set_task_state', 'set_auto_resume', 'todo_write',
})


def strip_blocked(names: Iterable[str]) -> tuple[str, ...]:
    """Ported with changes from hermes-agent@0a374d167 tools/delegate_tool_toolsets.py:_strip_blocked_tools."""
    return tuple(name for name in names if name not in CRITIC_BLOCKED_TOOLS)


def critic_tools(bindings: Iterable) -> tuple:
    """The only tool bindings a critic child may be given: declared READ effect and not on the deny list.

    Ported with changes from hermes-agent@0a374d167 tools/delegate_tool_toolsets.py:_strip_blocked_tools
    (L56: drop blocked toolsets) and _resolve_child_toolsets (a child gets a restricted set, never more).
    Anything written, executed or unclassified (WRITE_*, EXECUTE, UNKNOWN) is dropped.
    """
    return tuple(binding for binding in bindings
                 if binding.spec.effect is EffectClass.READ and binding.spec.name not in CRITIC_BLOCKED_TOOLS)


Reply = Annotated[str, Field(max_length=65536)]


class CaseTranscript(Frozen):
    """Trusted host projection of one case's run: the agent's own answer, the passages it cited and (RF-04) its tool calls, as
    the judge sees them (trace.project_trace: from the dispatch records, redacted and bounded)."""
    case_version_id: Digest
    answer: Reply | None
    cited_passages: tuple[CitedPassage, ...] = Field(default=(), max_length=32)
    tool_trace: ToolTrace | None = None
    document_passages: tuple[DocumentPassage, ...] = Field(default=(), max_length=32)   # The client's documents for it


class FailedCase(Frozen):
    case_version_id: Digest
    question: Text
    tile: Name
    difficulty: Literal['easy', 'medium', 'hard', 'very_hard']
    source: Literal['client', 'knowledge', 'real_data', 'scenario', 'safety', 'feedback', 'synthetic', 'client_request']   
    result: Literal['failed', 'indeterminate', 'invalid']
    mode: Literal['code', 'answer', 'judge', 'missing']
    incomplete: bool
    expected: Answer | Criteria | Behavior
    grade_reasons: tuple[str, ...]
    event_ids: tuple[Name, ...]
    answer: Reply | None
    cited_passages: tuple[CitedPassage, ...]
    # W2: how the failure was confirmed ("failed 2 of 2", "failed 2 of 3", "not confirmed: self-test budget": trials.py), so the
    # critic tells a confirmed failure from a single sample. None (a case decided on one sample) is left out of the dump, so the
    # evidence of every report without confirmation trials, and its digest, is unchanged.
    confirmed: Text | None = None
    # RF-04 (review finding L2): the case's tool calls in order, with their arguments, status and redacted, bounded results
    # (trace.ToolTrace), so a wrong argument or a missing call is something the critic can quote. Shown for failed cases only.
    # None (no call, or a report read without one) is left out of the dump, so the evidence of a case without calls, and its
    # digest, is unchanged.
    tool_trace: ToolTrace | None = None
    # The client's own document passages for the case ('s, hosts/quality_rule_passages), so the
    # critic can tell a wrong instruction from a wrong verdict. Left out of the dump when empty, so older evidence keeps its digest.
    document_passages: tuple[DocumentPassage, ...] = Field(default=(), max_length=32)

    @model_serializer(mode='wrap')
    def omit_an_unconfirmed_case(self, handler):
        data = handler(self)
        if data.get('confirmed') is None:
            data.pop('confirmed', None)
        if data.get('tool_trace') is None:
            data.pop('tool_trace', None)
        if not data.get('document_passages'):
            data.pop('document_passages', None)
        return data


class PassingExample(Frozen):
    """A passing case: the question, the agent's answer and a deterministic verdict. No expected result."""
    case_version_id: Digest
    question: Text
    tile: Name
    difficulty: Literal['easy', 'medium', 'hard', 'very_hard']
    mode: Literal['code', 'answer', 'judge', 'missing']
    grade_reasons: tuple[str, ...]
    answer: Reply | None
    cited_passages: tuple[CitedPassage, ...]


class CriticEvidence(Frozen):
    report_sha256: Digest
    evaluation_id: Name
    totals: dict[str, int]
    regressions: tuple[Digest, ...]
    failed: tuple[FailedCase, ...]
    passing: tuple[PassingExample, ...]

    @property
    def sha256(self) -> str:
        return digest(self)


class _Row(BaseModel):
    """The stored report row fields the critic may use; anything else in the row is ignored, not copied."""
    model_config = ConfigDict(extra='ignore', strict=True)
    id: Digest
    name: Text
    tile: Name
    difficulty: Literal['easy', 'medium', 'hard', 'very_hard']
    source: Literal['client', 'knowledge', 'real_data', 'scenario', 'safety', 'feedback', 'synthetic', 'client_request']   
    result: Literal['passed', 'failed', 'indeterminate', 'invalid']
    mode: Literal['code', 'answer', 'judge', 'missing']
    incomplete: bool
    evidence: list[str]
    event_ids: list[Name]
    expected: dict
    confirmation: dict | None = None   # W2: the trials.decide record of a case that ran confirmation trials


_TOTALS = ('passed', 'failed', 'indeterminate', 'invalid', 'incomplete', 'of')


def project_for_critic(stored: EvaluationReport, transcripts: Iterable[CaseTranscript] = (), *,
                       max_passing: int = 3, withheld: frozenset[str] = frozenset()) -> CriticEvidence:
    """Exactly what the critic may see. `withheld` holds held-out ids and any case the critic's
    provider may not see (for example sensitive ones): they are dropped whatever their result."""
    try:
        if type(max_passing) is not int or not 0 <= max_passing <= 16:
            raise ValueError('passing example count')
        if type(withheld) is not frozenset or any(type(item) is not str for item in withheld):
            raise ValueError('withheld ids')
        stored = EvaluationReport.model_validate_json(canonical(stored))
        if digest(stored.report) != stored.sha256 or stored.report.get('schema') != 1:
            raise ValueError('report is not an intact 04.98 report')
        rows = {}
        for raw in stored.report['cases']:
            row = _Row.model_validate(raw)
            if row.id in rows:
                raise ValueError('duplicate case row')
            rows[row.id] = row
        seen = {}
        for transcript in transcripts:
            item = CaseTranscript.model_validate_json(canonical(transcript))
            if item.case_version_id not in rows or item.case_version_id in seen:
                raise ValueError('transcript for an unknown or repeated case')
            seen[item.case_version_id] = item
        visible = [row for case_id, row in rows.items() if case_id not in withheld]
        totals = {**{key: sum(row.result == key for row in visible) for key in _TOTALS[:4]},
                  'incomplete': sum(row.incomplete for row in visible), 'of': len(visible)}
        regressions = tuple(sorted(_DIGEST.validate_python(item) for item in stored.report['regressions'] if item not in withheld))
        failed, passing = [], []
        for case_id in sorted(set(rows) - withheld):
            row, run = rows[case_id], seen.get(case_id)
            answer = run.answer if run is not None else None
            passages = run.cited_passages if run is not None else ()
            trace = run.tool_trace if run is not None and run.tool_trace is not None and (
                run.tool_trace.steps or run.tool_trace.left_out) else None
            if row.result == 'passed':
                if len(passing) < max_passing:
                    # A judge's reason may paraphrase the hidden rubric; only code reasons stay.
                    passing.append(PassingExample(case_version_id=case_id, question=row.name, tile=row.tile,
                        difficulty=row.difficulty, mode=row.mode, answer=answer, cited_passages=passages,
                        grade_reasons=tuple(without_asked_values(row.evidence)) if row.mode in ('code', 'answer') else ()))
                continue
            failed.append(FailedCase(case_version_id=case_id, question=row.name, tile=row.tile,
                difficulty=row.difficulty, source=row.source, result=row.result, mode=row.mode,
                incomplete=row.incomplete, expected=_expected(row.expected),
                grade_reasons=tuple(without_asked_values(row.evidence)), event_ids=tuple(row.event_ids), answer=answer,
                cited_passages=passages, confirmed=confirmation_text(row.confirmation), tool_trace=trace,
                document_passages=run.document_passages if run is not None else ()))
        return CriticEvidence(report_sha256=stored.sha256, evaluation_id=stored.evaluation_id, totals=totals,
                              regressions=regressions, failed=tuple(failed), passing=tuple(passing))
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        raise ValueError('invalid critic evidence inputs') from None


def _expected(raw):
    return _EXPECTED.validate_json(canonical(raw))


_EXPECTED = TypeAdapter(Answer | Criteria | Behavior)
_DIGEST = TypeAdapter(Digest)
