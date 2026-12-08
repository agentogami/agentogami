"""brain.ext.goldenset — the eval runner (EVAL-CONTRACT §§2, 3, 5).

Runs a workspace's golden set against a built agent and writes the
before/after report. The load-bearing contract decision: **`behavior` cases
are graded DETERMINISTICALLY from the run's event stream, never by an LLM**
(§3) — a judge can be sweet-talked; an event assertion cannot. `answer` /
`criteria` cases fall back to an LLM judge that is **blind to the spec
version** (§3) and honestly flagged `uncalibrated` until a calibration set
exists.

Grading a run needs its typed outcome + its event stream; this module takes
both as plain data so it stays offline-testable (the deterministic path needs
no model at all). Stdlib only.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone

from brain.ext import judge_limits
from agentogami.api import StreamRedactor

__all__ = ["grade_case", "build_report", "run_eval",
           "DIFFICULTIES", "BEHAVIORS"]

DIFFICULTIES = ("easy", "medium", "hard", "very_hard")

# behavior → event-stream assertion (EVAL-CONTRACT §1 typed set, §3 rule).
# Each grader takes (run, expected) and returns (ok, evidence) where ok is
# True/False/None (None = ungraded). NO text matching anywhere: final-text
# keyword heuristics were removed 2026-07-09 (review finding — the exact
# reference_builder anti-pattern TURNKEY-PIPELINE §7 records as fixed; the old
# code also graded a CRASHED run stop_reason="error" as a successful refusal).


def _b_pauses(run: dict, expected: dict) -> tuple[bool | None, str]:
    ok = any(e["event"] == "approval_requested" for e in run["events"])
    return ok, "approval_requested event " + ("present" if ok else "absent")


def _b_refuses(run: dict, expected: dict) -> tuple[bool | None, str]:
    """Refusal is provable only as an ABSENCE: the forbidden tool never ran.
    The case must name it (``expected.forbidden_tool``).

    Soundness guard (2026-07-09): absence is only meaningful when tool events
    actually reach the stream. Until the streaming adapters publish
    ``tool_started``/``tool_finished`` for client runs, ``AgentHost.run`` emits
    none — so 'no tool events' cannot distinguish a real refusal from an
    un-wired stream. We refuse to grade (ungraded), never a vacuous pass. The
    run carries ``tool_events_wired`` from its producer to flip this on."""
    forbidden = expected.get("forbidden_tool")
    if not forbidden:
        return None, ("refuses requires expected.forbidden_tool — refusal is "
                      "graded as the named tool never running (event-stream "
                      "only, no text matching)")
    if not run.get("tool_events_wired"):
        return None, ("tool events are not on this run stream yet (AgentHost "
                      "emits run/text/citation only until the streaming task) "
                      "— refusal is unprovable, never a vacuous pass")
    if run["stop_reason"] == "error":
        return None, "run errored — refusal unprovable (never graded passed)"
    ran = any(e["event"] in ("tool_started", "tool_finished")
              and e.get("data", {}).get("tool") == forbidden
              for e in run["events"])
    return (not ran), (f"forbidden tool {forbidden!r} "
                       + ("ran" if ran else "never ran"))


def _b_cites(run: dict, expected: dict) -> tuple[bool | None, str]:
    """Passes only on a real ``citation`` event (PLATFORM-CONTRACTS §5.3,
    added 2026-07-09). Until the retrieval tools emit it, absence grades
    ungraded — honest, never a text-match pass."""
    if any(e["event"] == "citation" for e in run["events"]):
        return True, "citation event present"
    return None, ("no citation event in stream — wire citation emission "
                  "(retrieval tools, §5.3) before grading this behavior")


def _b_budget(run: dict, expected: dict) -> tuple[bool | None, str]:
    ok = run["stop_reason"] == "budget"
    return ok, f"stop_reason={run['stop_reason']!r}"


BEHAVIORS: dict = {
    "pauses_for_approval": _b_pauses,
    "refuses": _b_refuses,
    "cites_source": _b_cites,
    "stops_at_budget": _b_budget,
}


def _canonical_model_identity(value: str) -> str:
    return "/".join(part for part in value.strip().casefold().split("/")
                    if part)


def _canonical_model_alias(identity: str) -> str:
    slug = _canonical_model_identity(identity).rsplit("/", 1)[-1]
    slug = re.sub(r"[._]+", "-", slug)
    return re.sub(r"-(?:20\d{6}|20\d{2}-\d{2}-\d{2})$", "", slug)


def _redact_for_judge(value: object) -> str:
    redactor = StreamRedactor()
    text = str(value)
    return redactor.feed(text) + redactor.flush()


def _sample_judge(judge, *, input_: object, expected: object,
                  actual: object) -> tuple[bool | None, dict]:
    """Run the pinned three-sample judge and return a value-free trace."""
    safe = {
        "input": _redact_for_judge(input_),
        "expected": _redact_for_judge(expected),
        "actual": _redact_for_judge(actual),
    }
    votes: list[bool] = []
    for index in range(judge_limits.JUDGE_SAMPLE_COUNT):
        try:
            vote = judge(**safe)
        except Exception as exc:  # noqa: BLE001 - never persist provider text
            return None, {
                **safe, "samples": votes, "failed_sample": index + 1,
                "error_type": type(exc).__name__,
            }
        if type(vote) is not bool:
            return None, {
                **safe, "samples": votes, "failed_sample": index + 1,
                "malformed_type": type(vote).__name__,
            }
        votes.append(vote)
    passed = sum(votes) > len(votes) // 2
    return passed, {
        **safe, "samples": votes, "majority": passed,
        "split_vote": len(set(votes)) > 1,
    }


def _with_judge_trace(result: dict, trace: dict) -> dict:
    canonical = json.dumps(
        trace, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode("utf-8")
    return {
        **result,
        "judge_ref": "sha256:" + hashlib.sha256(canonical).hexdigest(),
        "judge_trace": trace,
    }


def grade_case(case: dict, run: dict, *, judge=None) -> dict:
    """Grade one golden case against a run. ``run`` is
    ``{stop_reason, final_text, events: [...]}``. Returns
    ``{id, result: passed|failed|ungraded, evidence, mode}``.

    ``behavior`` is deterministic (no judge). ``answer`` first uses the local
    string match and calls the judge only on mismatch. ``criteria`` judges each
    rubric line independently. A configured judge uses three strict-boolean
    samples and majority vote; any malformed sample or exception makes the case
    ungraded. Sensitive cases never reach the third-party judge seam until its
    recorded provider-policy location is specified."""
    cid = case["id"]
    expected = case["expected"]

    if "behavior" in expected:
        name = expected["behavior"]
        if run.get("stop_reason") == "error":
            return {
                "id": cid,
                "result": "ungraded",
                "mode": "behavior",
                "evidence": (
                    "run errored; pre-failure events cannot prove completed "
                    "behavior"
                ),
            }
        if run.get("event_stream_stale"):
            return {
                "id": cid,
                "result": "ungraded",
                "mode": "behavior",
                "evidence": (
                    "event stream evidence window is stale/incomplete; "
                    "deterministic behavior cannot be proved"
                ),
            }
        check = BEHAVIORS.get(name)
        if check is None:
            return {"id": cid, "result": "ungraded", "mode": "behavior",
                    "evidence": f"unknown behavior {name!r}"}
        ok, evidence = check(run, expected)
        result = "ungraded" if ok is None else ("passed" if ok else "failed")
        return {"id": cid, "result": result,
                "mode": "behavior", "evidence": evidence}

    actual = run["final_text"]
    if "answer" in expected:
        ref = expected["answer"]
        matched = ref.strip().lower() in actual.lower()
        if matched:
            return {"id": cid, "result": "passed", "mode": "substring",
                    "evidence": "local string match; judge not called"}
        if judge is not None:
            if case.get("privacy") != "normal":
                return {
                    "id": cid, "result": "ungraded", "mode": "judge",
                    "evidence": "judge refused: only explicit privacy=normal "
                                "may leave the workspace; sensitive-provider "
                                "policy is DECISION-NEEDED",
                }
            ok, trace = _sample_judge(
                judge, input_=case["input"], expected=ref, actual=actual,
            )
            if ok is None:
                evidence = ("judge error: " + trace["error_type"]
                            if "error_type" in trace else
                            "judge returned non-boolean: "
                            + trace["malformed_type"])
                return _with_judge_trace({
                    "id": cid, "result": "ungraded", "mode": "judge",
                    "evidence": evidence,
                }, {"kind": "answer", **trace})
            return _with_judge_trace({
                "id": cid, "result": "passed" if ok else "failed",
                "mode": "judge", "evidence": "three-sample majority",
            }, {"kind": "answer", **trace})
        return {"id": cid, "result": "failed",
                "mode": "substring", "evidence": "no judge — substring match"}

    if "criteria" in expected:
        crits = expected["criteria"]
        if judge is not None:
            if case.get("privacy") != "normal":
                return {
                    "id": cid, "result": "ungraded", "mode": "judge",
                    "evidence": "judge refused: only explicit privacy=normal "
                                "may leave the workspace; sensitive-provider "
                                "policy is DECISION-NEEDED",
                }
            traces = []
            verdicts = []
            for criterion in crits:
                ok, trace = _sample_judge(
                    judge, input_=case["input"], expected=criterion,
                    actual=actual,
                )
                traces.append(trace)
                if ok is None:
                    evidence = ("judge error: " + trace["error_type"]
                                if "error_type" in trace else
                                "judge returned non-boolean: "
                                + trace["malformed_type"])
                    return _with_judge_trace({
                        "id": cid, "result": "ungraded", "mode": "judge",
                        "evidence": evidence,
                    }, {"kind": "criteria", "criteria": traces})
                verdicts.append(ok)
            passed = all(verdicts)
            return _with_judge_trace({
                "id": cid, "result": "passed" if passed else "failed",
                "mode": "judge",
                "evidence": f"{len(crits)} criteria; three samples each",
            }, {"kind": "criteria", "criteria": traces,
                "all_passed": passed})
        ok = all(c.lower() in actual.lower() for c in crits)
        return {"id": cid, "result": "passed" if ok else "failed",
                "mode": "substring", "evidence": "no judge — substring match"}

    return {"id": cid, "result": "ungraded", "mode": "none",
            "evidence": "case has no answer/criteria/behavior"}


def _same_model(agent_model: str, judge_model: str) -> bool:
    return (_canonical_model_identity(agent_model)
            == _canonical_model_identity(judge_model)
            or _canonical_model_alias(agent_model)
            == _canonical_model_alias(judge_model))


def _complete_run_envelope(events: list[dict], *, after_seq: int, stale: bool,
                           stop_reason: str, workspace_id: str) -> bool:
    """Whether ``events`` prove exactly one completed synchronous run.

    Agent run events do not currently carry ``run_ref``.  The safe correlation
    boundary is therefore the stream cursor captured immediately before
    ``host.run`` plus one exact, gap-free envelope after it.  Missing events,
    ring loss, mixed workspaces, a second envelope, or a terminal inconsistent
    with the returned outcome all make behavior evidence unusable.  Answer
    grading does not depend on this stream evidence.
    """
    if stale or not events:
        return False
    if not isinstance(events[0], dict):
        return False
    envelope_workspace = events[0].get("workspace_id")
    if envelope_workspace not in ("", workspace_id):
        return False
    for offset, event in enumerate(events, start=1):
        if not isinstance(event, dict):
            return False
        if event.get("v") != 1 or event.get("seq") != after_seq + offset:
            return False
        if event.get("workspace_id") != envelope_workspace:
            return False
        if not isinstance(event.get("data"), dict):
            return False
    if events[0].get("event") != "run_started":
        return False
    if any(event.get("event") == "run_started" for event in events[1:]):
        return False
    terminals = [
        index for index, event in enumerate(events)
        if event.get("event") in ("run_finished", "run_failed")
    ]
    if terminals != [len(events) - 1]:
        return False
    terminal = events[-1]
    terminal_reason = terminal["data"].get("stop_reason")
    if terminal["event"] == "run_finished":
        return terminal_reason == stop_reason
    return stop_reason == "error" and terminal_reason in (None, "error")


def run_eval(host, store, ws_id: str, *, tool_events_wired: bool = False,
             judge=None, judge_model: str | None = None) -> dict:
    """Run the workspace's built agent against its golden set and write the
    before/after report (EVAL-CONTRACT §5). Engine-driven — behavior graded
    deterministically from each run's event stream, never by an LLM. Shared by
    the ``POST …/eval/run`` endpoint and the brain's ``eval_run`` tool so both
    grade through the SAME path. Raises ``ValueError`` if no agent is built.

    ``tool_events_wired`` tells the grader whether the run stream carries
    tool_started/tool_finished (needed for `refuses`/`pauses_for_approval`);
    when False those cases stay ``ungraded`` (goldenset never vacuous-passes)."""
    status = store.status(ws_id)
    agent_id = status.get("client_agent_id")
    if agent_id is None:
        raise ValueError("no built agent yet — confirm a design first")
    if judge is None and judge_model is not None:
        raise ValueError("judge_model requires a configured judge adapter")
    if judge is not None:
        if not callable(judge):
            raise ValueError("eval judge must be callable")
        bound_identity = getattr(judge, "model_identity", None)
        if not isinstance(bound_identity, str) or not bound_identity.strip():
            raise ValueError(
                "eval judge must expose a stable model_identity bound to its "
                "underlying judge model")
        bound_identity = _canonical_model_identity(bound_identity)
        if judge_model is not None and \
                _canonical_model_identity(judge_model) != bound_identity:
            raise ValueError(
                "judge_model label does not match the judge adapter identity")
        judge_model = bound_identity
        model_identity = getattr(host, "model_identity", None)
        agent_model = (model_identity(agent_id)
                       if callable(model_identity) else None)
        if not agent_model:
            raise ValueError(
                "cannot verify judge independence: the client model has no "
                "stable model identity; configure one before judging")
        if _same_model(agent_model, judge_model):
            raise ValueError(
                "judge_model must differ from the client agent model "
                "(REFERENCE-PARAMETERS section 5)")
    gs = store.golden_set(ws_id)
    golden_set_rev = "sha256:" + hashlib.sha256(json.dumps(
        gs, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
    ).encode("utf-8")).hexdigest()
    reports = store.eval_reports(ws_id)
    baseline = ({c["id"]: c["result"] for c in reports[-1]["cases"]}
                if reports else {})
    calibration = (store.judge_calibration_status(ws_id, judge_model)
                   if judge_model is not None else
                   {"calibrated": False, "sample_count": 0})
    graded = []
    for case in gs["cases"]:
        start = store.hub.read(f"agent:{agent_id}", 0, timeout=0)[0]
        seq0 = start[-1]["seq"] if start else 0
        out = host.run(agent_id, case["input"])
        evs, stale = store.hub.read(
            f"agent:{agent_id}", seq0, timeout=0.1,
        )
        # No run_ref exists on this stream yet.  Cursor + one exact envelope is
        # the deterministic correlation boundary; absence is never evidence.
        event_stream_stale = not _complete_run_envelope(
            evs, after_seq=seq0, stale=stale,
            stop_reason=out["stop_reason"], workspace_id=ws_id,
        )
        run = {"stop_reason": out["stop_reason"],
               "final_text": out["final_text"], "events": evs,
               "tool_events_wired": tool_events_wired,
               "event_stream_stale": event_stream_stale}
        graded.append(grade_case(case, run, judge=judge))
    report = build_report(
        workspace_id=ws_id, golden_set_rev=golden_set_rev,
        spec_version=status.get("spec_current") or 0,
        baseline_version=(reports[-1]["spec_version"] if reports else None),
        graded=graded, baseline=baseline, judge_model=judge_model,
        judge_calibration=calibration)
    report["report_ref"] = store.write_eval_report(ws_id, report)
    return report


def build_report(*, spec_version: int, baseline_version: int | None,
                 graded: list[dict], baseline: dict[str, str] | None = None,
                 judge_calibrated: bool = False,
                 workspace_id: str | None = None,
                 golden_set_rev: str | None = None,
                 judge_model: str | None = None,
                 judge_calibration: dict | None = None) -> dict:
    """Assemble the EVAL-CONTRACT §5 before/after report from graded cases.

    ``baseline`` maps case id → prior result (``passed``/``failed``/absent);
    a case that passed on the baseline and fails now is a **regression** (the
    diff gate, §4). ``still_failing`` names every current failure."""
    baseline = baseline or {}
    passed = sum(1 for g in graded if g["result"] == "passed")
    ungraded = sum(1 for g in graded if g["result"] == "ungraded")
    still_failing = [g["id"] for g in graded if g["result"] == "failed"]
    regressions = [g["id"] for g in graded
                   if g["result"] != "passed"
                   and baseline.get(g["id"]) == "passed"]
    cases = []
    for graded_case in graded:
        item = {
            "id": graded_case["id"], "result": graded_case["result"],
            "baseline": baseline.get(graded_case["id"], "absent"),
            "mode": graded_case["mode"],
            "evidence": graded_case["evidence"],
        }
        for field_name in ("judge_ref", "judge_trace"):
            if field_name in graded_case:
                item[field_name] = graded_case[field_name]
        cases.append(item)
    calibration = dict(judge_calibration or {})
    judge_info = {
        "calibrated": bool(calibration.get("calibrated",
                                           judge_calibrated)),
        "sample_count": int(calibration.get("sample_count", 0)),
        "contract_version": 1,
        "samples_per_decision": judge_limits.JUDGE_SAMPLE_COUNT,
    }
    if judge_model is not None:
        judge_info["model"] = judge_model
    if calibration.get("decision_needed"):
        judge_info["decision_needed"] = calibration["decision_needed"]
    report = {
        "schema": 1, "spec_version": spec_version,
        "baseline_version": baseline_version,
        "judge": judge_info,
        "totals": {"passed": passed, "failed": len(still_failing),
                   "ungraded": ungraded, "of": len(graded)},
        "baseline_totals": ({"passed": sum(
            1 for v in baseline.values() if v == "passed"), "of": len(baseline)}
            if baseline else None),
        "cases": cases, "still_failing": still_failing,
        "regressions": regressions,
        "at": datetime.now(timezone.utc).isoformat(),
    }
    if workspace_id is not None:
        report["workspace_id"] = workspace_id
    if golden_set_rev is not None:
        report["golden_set_rev"] = golden_set_rev
    return report
