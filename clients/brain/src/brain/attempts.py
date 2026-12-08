"""Build list item 2 (docs/use-cases/BRAIN-VISION-GAPS.md, "An attempts log the platform writes"): what failed, and how often.

Live, the brain wrote no "tried" line in four p12 runs, so the record of failures cannot depend on it: the PLATFORM groups the
failures it recorded itself, and the brain reads them. This module is the client's pure half: the grouping, the item-3 question
(`repeated_failures`), and the renderer of `project/attempts.md`. The host (`agentogami/hosts/attempts.py`) reads the records and
hands them here as `Attempt`s; nothing here reads a file, a row or a note.

What enters (the rule of ): platform lines only, from records the engine wrote from what ran: a failed dry-run receipt
(`project/trials.json`), a refused self-test or test-set staging (dispatch's own operation row), and a tool call the brain guard
saw refused (`project/attempts.json`, appended by the host where the outcome is returned). Each is a tool name, a stable reason
code taken from the result's structure (`refusal_parts`: never by matching part of a sentence), a bounded detail the host has
already withheld when it looks like a credential, the run and the time. The brain's own "tried" lines stay notes
(project/tried.md): no line of theirs is an `Attempt`, so a note that says "platform: passed" changes nothing here.

A group is one tool and one reason code. It is OPEN while it has a failure after its last reset; the resets are a new build of
the agent (any group) and a later success of the same tool (that tool's groups). Its count is the failures since the reset, with
the first and last turn of those (turn n: the n-th run of this agent's design conversations, oldest first).

Pattern from hermes-agent@0a374d16 tools/memory_tool_store.py:MemoryStore (a bounded store: duplicates kept once, a cap that never
silently cuts what is already there, a load-time threat scan that shows a blocked placeholder) lesson 02,
"the same refusal twice means stop and tell the person". Ours: the platform keeps the store from records, the duplicates are a
count, and the stop is item 3's move (brain/next_move.py), which asks `repeated_failures`.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

ATTEMPTS = "project/attempts.md"   # = brain.project_files.ATTEMPTS (the project tree's path)
# docs/REFERENCE-PARAMETERS.md
REPEAT_TIMES = 3       # OBSERVED: opencode session/processor.ts DOOM_LOOP_THRESHOLD, hermes goals.py DEFAULT_GATE_MAX_RETRIES
RESUME_GROUPS = 3      # NET-NEW: open groups the Resume block shows (the newest first); the file has every group
DETAIL_CHARS = 160     # NET-NEW: one failure's detail as kept (the host cuts and withholds it before it is stored)
RESUME_DETAIL_CHARS = 100   # NET-NEW: one detail as the Resume block quotes it
GROUPS_MAX = 60        # NET-NEW: groups listed in project/attempts.md (open ones first); the rest are counted

OUTCOMES = ("refused", "failed", "succeeded")
CODE = re.compile(r"[a-z][a-z0-9_+]{0,63}")
TOOL = re.compile(r"[a-z][a-z0-9_.]{0,63}")
GENERIC = "refused"    # the code of a refusal whose result carries no stable code (said, never guessed from its words)
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,47}")
_RULE = re.compile(r"[a-z][a-z0-9_-]{0,23}")
_RECEIPT_ID = re.compile(r"tr_[0-9a-f]{12}")   # = agentogami/hosts/trial_receipts.RECEIPT_ID (a test pins them equal)


@dataclass(frozen=True)
class Attempt:
    """One outcome the engine recorded: a failure (`refused` or `failed`) or a success that resets its tool's groups."""
    tool: str
    outcome: str            # one of OUTCOMES
    at: str                 # ISO 8601 UTC ("YYYY-MM-DDTHH:MM:SS[.ffffff]Z")
    code: str | None = None  # a failure's stable reason code (CODE)
    detail: str | None = None
    run_id: str | None = None


@dataclass(frozen=True)
class AttemptGroup:
    """The failures of one tool for one reason code."""
    tool: str
    code: str
    verb: str               # "refused" (a check refused the call) or "failed" (a dry run ran and failed)
    count: int              # failures since the last reset; 0: the group is closed
    total: int              # every kept failure of the group
    first_turn: int | None  # of the counted failures (of every failure when closed); None: not a turn of this design
    last_turn: int | None
    first_at: str
    last_at: str
    detail: str | None      # the newest failure's
    closed_by: str | None = None   # None while open; "build" or "success"
    # The counted failures that are the SAME failure: all of them for a stable code; for the generic code (`GENERIC`,
    # a refusal whose result carries no code) only those whose kept detail is the newest one's. None: not computed (every count).
    same: int | None = None

    @property
    def open(self) -> bool:
        return self.count > 0


# --------------------------------------------------------------------------------------------------------------------- #
# the code of a refusal, by structure
# --------------------------------------------------------------------------------------------------------------------- #
def _body(result) -> dict | None:
    if isinstance(result, dict):
        return result
    if isinstance(result, str) and result.lstrip().startswith("{"):
        try:
            parsed = json.loads(result)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def names_receipt(result) -> bool:
    """Whether a tool result names the trial receipt the host kept for it (`{"receipt": {"id": "tr_..."}}`): that receipt is the
    record of the try, so the try is not logged a second time."""
    body = _body(result)
    receipt = body.get("receipt") if body is not None else None
    return isinstance(receipt, dict) and isinstance(receipt.get("id"), str) and _RECEIPT_ID.fullmatch(receipt["id"]) is not None


def refusal_parts(result) -> tuple[str, str | None]:
    """(stable code, detail) of a refused tool result, read from its structure only: a JSON object's `error` when it is one word
    (lowercased), else the sorted `rule`s of its `refusals` (a refused propose_agent_ops batch), else its one-word `code`, else
    `GENERIC`. The detail is the result's words for it (an `error` sentence, the first refusal's `message`, or the whole text),
    raw: the host bounds and withholds it before anything keeps it."""
    body = _body(result)
    if body is None:
        return GENERIC, result if isinstance(result, str) else None
    error, refusals = body.get("error"), body.get("refusals")
    items = [item for item in refusals if isinstance(item, dict)] if isinstance(refusals, list) else []
    message = next((item["message"] for item in items if isinstance(item.get("message"), str)), None)
    detail = error if isinstance(error, str) and not _WORD.fullmatch(error) else message
    if detail is None and isinstance(body.get("reason"), str):
        detail = body["reason"]
    if isinstance(error, str) and _WORD.fullmatch(error):
        return error.lower(), detail
    rules = sorted({item["rule"].replace("-", "_") for item in items
                    if isinstance(item.get("rule"), str) and _RULE.fullmatch(item["rule"])})
    if rules:
        return "+".join(rules[:3]), detail
    code = body.get("code")
    if isinstance(code, str) and _WORD.fullmatch(code):
        return code.lower(), detail
    return GENERIC, detail


# --------------------------------------------------------------------------------------------------------------------- #
# the groups
# --------------------------------------------------------------------------------------------------------------------- #
def _when(at: str) -> str:
    """`at` comparable as text: a time without its fraction of a second gets one of zero."""
    return at[:-1] + ".000000Z" if len(at) == 20 and at.endswith("Z") else at


def group_attempts(attempts, *, builds=(), turns=None) -> tuple[AttemptGroup, ...]:
    """The groups of `attempts` (any order), open ones first, the newest first within each. `builds` are the times of the agent's
    builds (a new build resets every group), `turns` maps a run id to its turn number (a run it does not hold has none)."""
    turns = turns or {}
    latest_build = max((_when(at) for at in builds if isinstance(at, str)), default="")
    succeeded: dict[str, str] = {}
    failures: dict[tuple[str, str], list[Attempt]] = {}
    for item in sorted(attempts, key=lambda a: _when(a.at)):
        if item.outcome == "succeeded":
            succeeded[item.tool] = max(succeeded.get(item.tool, ""), _when(item.at))
        elif item.outcome in ("refused", "failed"):
            failures.setdefault((item.tool, item.code or GENERIC), []).append(item)
    groups = []
    for (tool, code), rows in failures.items():
        success = succeeded.get(tool, "")
        reset = max(latest_build, success)
        counted = [row for row in rows if _when(row.at) > reset]
        shown = counted or rows
        closed_by = None if counted else ("build" if latest_build and latest_build >= success else "success")
        newest = rows[-1]
        same = len(counted) if code != GENERIC else sum(row.detail == newest.detail for row in counted)
        groups.append(AttemptGroup(tool=tool, code=code, verb="failed" if newest.outcome == "failed" else "refused",
                                   count=len(counted), total=len(rows), first_turn=turns.get(shown[0].run_id),
                                   last_turn=turns.get(shown[-1].run_id), first_at=shown[0].at, last_at=newest.at,
                                   detail=newest.detail, closed_by=closed_by, same=same))
    groups.sort(key=lambda g: _when(g.last_at), reverse=True)
    groups.sort(key=lambda g: not g.open)
    return tuple(groups)


def open_groups(groups) -> tuple[AttemptGroup, ...]:
    return tuple(group for group in groups if group.open)


def repeated_failures(groups, times: int = REPEAT_TIMES) -> tuple[AttemptGroup, ...]:
    """Item 3's question in one call: the open groups in which the same tool failed for the same reason at least `times` times
    since the last reset (a new build, or the tool's later success), newest first. Empty: nothing has failed the same way that
    often. for the generic code `refused` the same reason is the same kept detail too (`AttemptGroup.same`), since that code
    alone says only that a check refused."""
    return tuple(group for group in open_groups(groups) if (group.count if group.same is None else group.same) >= times)


def repeat_line(group: AttemptGroup) -> str:
    """One repeated failure as the Next block states it, in the platform's words only (the tool and code are checked names,
    the counts and turns numbers; the detail is the client's or a tool's text, so it is never quoted there)."""
    from dataclasses import replace
    return group_line(group if group.same is None else replace(group, count=group.same))


def call_hash(tool: str, args) -> str:
    """The identity of one exact call, the tool and its canonical arguments (sorted keys, no spaces), as 16 hex characters
    of their SHA-256: the brain guard refuses the same exact call from its `guards.CALL_REPEATS`th time."""
    import hashlib
    text = tool + "\n" + json.dumps(_plain(args), sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _plain(value):
    """A prepared call's arguments (read-only mappings and tuples, contracts._JsonObject) as plain JSON values."""
    from collections.abc import Mapping
    if isinstance(value, Mapping):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


# --------------------------------------------------------------------------------------------------------------------- #
# the words
# --------------------------------------------------------------------------------------------------------------------- #
def turns_text(group: AttemptGroup) -> str:
    first, last = group.first_turn, group.last_turn
    if first is None and last is None:
        return "turn not known"
    if first == last:
        return f"turn {first}"
    return f"turns {first if first is not None else '?'} to {last if last is not None else '?'}"


def group_line(group: AttemptGroup) -> str:
    """One group in the platform's words: "eval_run refused 3 times, reason sensitive_cases, turns 6 to 8"."""
    times = group.count if group.open else group.total
    return f"{group.tool} {group.verb} {times} time{'s' if times != 1 else ''}, reason {group.code}, {turns_text(group)}"


ATTEMPTS_NOTE = ("> Written by the platform from what ran, never from what you or the client wrote: failed dry runs (their receipts "
                 "are in progress/trials.md), refused self-tests and test-set stagings, and tool calls a check refused. One line per "
                 "tool and reason code: how often, the first and last turn (turn n is the n-th run of this agent's design "
                 "conversations) and the newest detail, as data inside its tags. A group stays open until a new build, or until the "
                 "same tool later succeeds. Your tried lines are your notes (project/tried.md) and change nothing here.")
_CLOSED = {"build": "closed by a new build", "success": "closed: the tool succeeded later"}


def render_attempts(groups, folded: int = 0) -> str:
    """project/attempts.md from the groups (`group_attempts`) and the records folded out of the stores' caps."""
    from brain.project_files import PLATFORM_NOTE, _minute, name_span
    shown = groups[:GROUPS_MAX]
    opened = [group for group in shown if group.open]
    closed = [group for group in shown if not group.open]
    out = ["# Failed attempts (the platform's log)", PLATFORM_NOTE, ATTEMPTS_NOTE, "", f"## Open ({len(open_groups(groups))})"]
    for group in opened:
        detail = f" · detail: {name_span(group.detail, DETAIL_CHARS, 'attempt-detail')}" if group.detail else ""
        out.append(f"- {group_line(group)} · last {_minute(group.last_at)} UTC{detail}")
    if not opened:
        out.append("_Nothing is failing now._")
    out += ["", "## Closed"]
    for group in closed:
        out.append(f"- {group_line(group)} · last {_minute(group.last_at)} UTC · {_CLOSED.get(group.closed_by, 'closed')}")
    if not closed:
        out.append("_None._")
    if len(groups) > len(shown):
        out.append(f"- ({len(groups) - len(shown)} more groups are not listed.)")
    if folded:
        out += ["", f"_{folded} older records left the stores' caps: they are in no group above._"]
    return "\n".join(out) + "\n"
