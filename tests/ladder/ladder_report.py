"""Per-step results of a ladder run, and the open product defects the ladder has found (05.39).

A rung runs its steps in order. Each is recorded as passed, failed, or NOT RUN (an earlier step failed, so it never started).
A failed step is EXPECTED only when every cause matches an entry of `KNOWN_DEFECTS` (the step, and a signature that occurs in the
cause): that is how routine CI stays green while a product defect is open and still turns red on any other failure.

* A `not_run` row is its own counted state, never a waived pass. It is tolerated in routine CI only when the step that blocked it
  is itself a waived known defect. Export, package, boot and smoke (`UNWAIVABLE`) are never waived when they RUN; when they do not run
  they are `not_run`, counted and printed.
* An entry is STALE when its step ran for its rung and the entry's signature matched none of the step's causes (the step passed, or
  it failed for other reasons only): `fixed_defects()` reports it and the job is red until it is removed.
* `AGENTOGAMI_LADDER_STRICT=1` ignores the list: every known defect and every `not_run` row is red. The release-candidate run uses it
  (ci.yml input `ladder-strict`, set by release.yml), so a release needs a ladder with no waived and no not-run row.
"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path

# Step 1 of the brief (designed through the conversation, ending at Deliver) is reported as three rows: `design` (typed
# operations and the approved build), `selftest` (04.98 on the approved set, safety pack included) and `deliver` (the spec
# review card, the approval and the Deliver click). Export is needed before `check` and `test` can run on a project, so the
# runner exports first; the rows keep the brief's order in the report. `improve` is rung 2's improvement round (04.99).
STEPS = ('design', 'selftest', 'deliver', 'improve', 'check', 'test', 'export', 'package', 'boot', 'smoke')
UNWAIVABLE = frozenset({'export', 'package', 'boot', 'smoke'})


@dataclass(frozen=True)
class Defect:
    id: str
    rungs: tuple[int, ...]
    step: str
    signature: str          # text that occurs in the step's failure detail
    summary: str
    repro: str
    waivable: bool = True   # False: documents a failure that stays red when its step runs (export, package, boot, smoke)


# D1 (safety applicability), D2 (agentogami test needs a client READ tool), D3 (the B7 baseline), D5 (WooCommerce wiring) and D7
# (export refuses woocommerce) and D6 (no way to add a named query: L4's propose_named_query, proven by
# tests/hosts/test_database_typed_journey.py) and D4 (no brain path from a critic finding to an ingest: the improve step now passes) were product defects the ladder found; all are
# fixed. Open: none; a new defect is listed here with its repro, never waived silently.
KNOWN_DEFECTS: tuple[Defect, ...] = ()


@dataclass
class Result:
    rung: int
    step: str
    ok: bool
    detail: str = ''
    defect: str | None = None       # the KNOWN_DEFECTS ids this failure matches (waived)
    not_run: bool = False           # the step never started because an earlier one failed
    blocked_by: str | None = None   # for a not_run row: the step that stopped it
    explained_by: str | None = None # for a not_run row: the waived defect of that step (None: unexplained, or strict)


@dataclass
class Run:
    rung: int
    results: list[Result] = field(default_factory=list)
    notes: dict = field(default_factory=dict)
    matched: set = field(default_factory=set)

    def record(self, step: str, ok: bool, detail: str = '', causes: tuple[str, ...] = (), blocked_by: 'Result | None' = None) -> Result:
        """`causes` are the distinct reasons a failed step failed. The step is waived only when EVERY cause matches a known
        defect of this rung and step, so a new failure never hides behind an old one. A step that could not run because an
        earlier one failed (`blocked_by`) is recorded as `not_run`, never as waived."""
        strict = os.environ.get('AGENTOGAMI_LADDER_STRICT') == '1'
        if blocked_by is not None:
            result = Result(self.rung, step, False, detail[:1200], None, True, blocked_by.step,
                            None if strict else blocked_by.defect)
            self.results.append(result)
            return result
        found = [next((d.id for d in KNOWN_DEFECTS if d.step == step and self.rung in d.rungs and d.signature in cause), None)
                 for cause in (causes or (detail,))]
        if not ok:
            self.matched.update(i for i in found if i)
        defect = None
        if not ok and step not in UNWAIVABLE and not strict and all(found):
            defect = ','.join(sorted(set(found)))
        result = Result(self.rung, step, ok, detail[:1200], defect)
        self.results.append(result)
        return result

    def unexpected(self) -> list[Result]:
        """Every red row: a failure no known defect explains, a not-run row nothing waived explains, and (strict) all of them."""
        return [r for r in self.results if not r.ok and r.defect is None and r.explained_by is None]

    def waived(self) -> list[Result]:
        return [r for r in self.results if not r.ok and not r.not_run and r.defect is not None]

    def not_run_rows(self) -> list[Result]:
        return [r for r in self.results if r.not_run]

    def fixed_defects(self) -> list[Defect]:
        """Stale entries: the step ran for this rung (it was not a `not_run` row) and the entry's signature matched none of
        its causes. The entry must be removed."""
        ran = {r.step for r in self.results if not r.not_run}
        return [d for d in KNOWN_DEFECTS if self.rung in d.rungs and d.step in ran and d.id not in self.matched]

    def table(self) -> str:
        lines = [f'rung {self.rung}']
        for result in self.results:
            mark = ('pass' if result.ok else f'NOT RUN (blocked by {result.blocked_by}' +
                    (f', known defect {result.explained_by})' if result.explained_by else ', unexplained)') if result.not_run
                    else 'FAIL (known defect ' + result.defect + ')' if result.defect else 'FAIL')
            lines.append(f'  {result.step:<8} {mark}  {result.detail.splitlines()[0][:140] if result.detail else ""}')
        return '\n'.join(lines)


def write_report(run: Run, folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f'rung-{run.rung}.json'
    counts = {'passed': sum(r.ok for r in run.results), 'waived': len(run.waived()), 'not_run': len(run.not_run_rows()),
              'unexpected': len(run.unexpected()), 'stale_defects': [d.id for d in run.fixed_defects()]}
    path.write_text(json.dumps({'rung': run.rung, 'counts': counts, 'results': [asdict(r) for r in run.results],
                                'notes': run.notes}, indent=2, sort_keys=True, default=str), encoding='utf-8')
    return path
