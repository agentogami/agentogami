"""A person lists their own background tasks and pauses, resumes or stops them.

Two routes on the one host, both for the signed-in person only:

- `GET /api/tasks`: the person's own tasks that hold live work or are paused (`TaskControls.holding`, the rule 's cap
  counts). Per person, not per workspace: the cap is per person across workspaces, so a person stuck at the cap must see every
  task that holds a place wherever it began, and a task records its workspace only through the run that created it (which tasks
  admitted before d483a4b2 lack).
- `PUT /api/tasks/{task_id}/state`: `{state: paused | stopped | active, expected_revision}` and nothing else. The host passes a
  fixed reason; the client sends none. It goes through `TaskStarter.control`: the task compare-and-set is the durable stop
  intent, runs are cancelled after the commit, and the scanner re-cancels a paused or stopped task. A task that does not exist
  and one that is not the caller's are the same 404; a stale revision is 409 and changes nothing.

Every refusal below is a class, never a message read: `capabilities/tasks/adapter.py` (`TaskMoved`, `TaskTransitionRefused`) and
`hosts/task_controls.py` (`TaskControlRefused`, `TaskAllowanceEnded`, `TaskPersonCapFull`, `TaskCapacityFull`).

Router, bearer dependency and body reading as `hosts/policy_routes.py` and `hosts/session_mode.py`. Stop (reason `cancelled`) is
final: the state machine has no step out of `stopped` (`mutations.py:state_conditions`).
"""

import logging
from typing import TYPE_CHECKING, Annotated, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agentogami.capabilities.tasks.adapter import TaskMoved, TaskTransitionRefused
from agentogami.capabilities.tasks.mutations import PERSON_PAUSE
from agentogami.contracts import GuardViolation, NotFound, Principal
from agentogami.hosts.auth import Authenticator
from agentogami.hosts.task_accounting import TaskAccountingActive, TaskAccountingUnavailable, TaskUnresolvedWork
from agentogami.hosts.task_controls import TaskAllowanceEnded, TaskCapacityFull, TaskControlRefused, TaskPersonCapFull
from agentogami.hosts.task_starter_rows import TaskRevisionMoved

if TYPE_CHECKING:
    from agentogami.hosts.wiring import Kernel

log = logging.getLogger(__name__)

# The fixed reasons the host records. `SetTaskState` accepts any nonblank reason for paused and active and `cancelled` or `failed`
# for stopped, and refuses the reserved pause reasons to the model, so `PERSON_PAUSE` on a paused task is the host's word that the
# signed-in person paused it, and a person's pause binds the brain (`state_conditions`). The brain reads a paused task's reason in
# its task brief. `state_conditions` stores no reason for `active`, so the resume reason is only the nonblank text the validator needs.
REASONS = {"paused": PERSON_PAUSE, "stopped": "cancelled", "active": "resume"}
# DECISION-NEEDED: no limit on the paused tasks listed (`TaskControls.holding`); see .

_STATE_NAMES = {"open": "waiting to start", "active": "running", "waiting": "waiting", "verifying": "being checked",
                "paused": "paused", "stopped": "stopped", "done": "finished", "partial": "finished"}
_VERBS = {"paused": "paused", "stopped": "stopped", "active": "resumed"}


class TaskStateBody(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    state: Literal["paused", "stopped", "active"]
    expected_revision: int = Field(ge=0, strict=True)


class BackgroundTask(BaseModel):
    """One task that holds a place toward the person's cap or is paused or open. A `stopped`, `done` or `partial` one is listed
    only because something it started still holds its place: it has no controls. `started_at` is when its first run began (none
    before it has run); `deadline` is the time its allowance ends. `can_resume` is true only for a paused task whose allowance is not
    used up (`TaskControls.allowance_ended`, the rule the person's own Resume applies): a paused task with it false can only be stopped."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    task_id: str
    objective: str
    state: Literal["open", "active", "waiting", "verifying", "paused", "stopped", "done", "partial"]
    waiting_reason: str | None
    revision: int
    started_at: str | None
    deadline: str | None
    can_resume: bool = False
    # A build's host-made task (`task_controls.host_build_task`): "improvement" or "self_test", so Studio names it in the
    # person's language; none for every other task, which shows its own objective
    kind: Literal["improvement", "self_test"] | None = None


class BackgroundTasks(BaseModel):
    """The person's tasks, and whether this token may change them (`tasks.write`, current)."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    tasks: list[BackgroundTask]
    can_control: bool


class TaskControlled(BaseModel):
    """The task after a change: its new state and revision, which the next change must send. `open` (round 11): a Resume
    of a build's host-made improvement task returns it to its resting state; its own claims activate it."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    task_id: str
    state: Literal["paused", "stopped", "active", "open"]
    waiting_reason: str | None
    revision: int


def _refusal(error: GuardViolation) -> JSONResponse:
    """A refused change: its status, a plain sentence (`detail`) and a short code (`reason`) Studio translates. Nothing was written."""
    if isinstance(error, (TaskMoved, TaskRevisionMoved)):
        return _answer(409, "stale", "This task changed since you last looked. The list has been refreshed; try again.")
    if isinstance(error, TaskTransitionRefused):
        if error.current in {"stopped", "done", "partial"}:
            return _answer(409, "final", f"A {_STATE_NAMES.get(error.current, error.current)} task can't be {_VERBS.get(error.target, error.target)}.")
        return _answer(409, "not_allowed", f"A {_STATE_NAMES.get(error.current, error.current)} task can't be {_VERBS.get(error.target, error.target)}.")
    if isinstance(error, TaskAllowanceEnded):
        return _answer(409, "allowance_ended", "This task has used up its allowance (its runs, its spend or its time), so it can't be resumed.")
    if isinstance(error, TaskPersonCapFull):
        # Not "stop one first": a stopped task can still hold its place (an unknown step), so a Stop may not free one.
        return _answer(409, "person_cap_full", "You already have as many background tasks holding work as the assistant allows. "
                                               "This one can be resumed once another has finished.")
    if isinstance(error, TaskCapacityFull):
        return _answer(409, "assistant_busy", "The assistant is holding as much background work as it can right now. Try again later.")
    if isinstance(error, TaskAccountingActive):   # a run of the task's tree (a child too) has not ended: the pause's cancel is still reaching it
        return _answer(409, "still_stopping", "This task is still finishing its last step. Try again in a moment.")
    if isinstance(error, TaskUnresolvedWork):
        return _answer(409, "unknown_step", "A step's outcome isn't known yet, so this task can't be resumed.")
    if isinstance(error, TaskAccountingUnavailable):
        return _answer(409, "usage_unavailable", "This task's usage can't be read right now, so it can't be resumed.")
    if isinstance(error, TaskControlRefused):
        if error.kind == "approval":
            return _answer(403, "policy_approval", "Your assistant's policy needs a reviewer's approval to change a task, and that can't be done from here.")
        if error.kind == "paused":
            return _answer(403, "policy_paused", "Changing tasks is switched off by your assistant's policy right now.")
        if error.kind == "unconfirmed":
            return _answer(409, "start_unconfirmed", "This task's last start is still being confirmed, so it can't be resumed yet.")
        return _answer(403, "no_authority", "You don't have permission to change tasks.")
    log.warning("task control refused for a reason the route has no sentence for: %s", error)
    return _answer(409, "refused", "This task can't be changed right now.")


def _answer(status: int, reason: str, detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail, "reason": reason}, status_code=status)


def _time(value) -> str | None:
    return None if value is None else value.isoformat()


def task_control_router(kernel: "Kernel", authenticator: Authenticator) -> APIRouter:
    from agentogami.hosts.api import _json_body, bearer

    actor = Annotated[Principal, Depends(bearer(authenticator))]
    router = APIRouter(prefix="/api/tasks", tags=["tasks"])

    def starter():
        # A deployment without the tasks capability has no starter: no list, and every id is a missing task.
        return getattr(kernel.runtime, "_task_starts", None)

    async def body(request: Request, _principal: actor) -> TaskStateBody:
        try:
            data = _json_body(await request.body(), request.headers.get("content-type"))
        except ValueError:
            raise RequestValidationError([{"type": "json_invalid", "loc": ("body",), "msg": "JSON decode error"}]) from None
        try:
            return TaskStateBody.model_validate(data)
        except ValidationError as refused:
            raise RequestValidationError([
                {**error, "loc": ("body", *error["loc"])}
                for error in refused.errors(include_url=False, include_input=False, include_context=False)
            ]) from None

    @router.get("", response_model=BackgroundTasks)
    async def listing(principal: actor):
        found = starter()
        # A token without `tasks.read` is not shown what the tasks are: an empty list, never a refusal that would paint an error.
        if found is None or "tasks.read" not in principal.scopes:
            return BackgroundTasks(tasks=[], can_control=False)
        try:
            rows, can_control = await found.holding(principal)   # the same current-authority check as the write
        except GuardViolation as refused:
            return _refusal(refused)
        return BackgroundTasks(can_control=can_control, tasks=[BackgroundTask(
            task_id=row["task_id"], objective=row["objective"], state=row["state"], waiting_reason=row["waiting_reason"],
            revision=row["revision"], started_at=_time(row["started_at"]),
            deadline=(row["scope_snapshot"] or {}).get("deadline"), can_resume=row["can_resume"], kind=row.get("kind")) for row in rows])

    @router.put("/{task_id}/state", response_model=TaskControlled)
    async def change(task_id: str, principal: actor, change: Annotated[TaskStateBody, Depends(body)]):
        found = starter()
        if found is None:
            raise NotFound("no owned task")
        try:
            row = await found.control(principal, task_id, change.expected_revision, change.state, REASONS[change.state])
        except GuardViolation as refused:
            return _refusal(refused)
        return TaskControlled(task_id=row["task_id"], state=row["state"], waiting_reason=row["waiting_reason"],
                              revision=row["revision"])

    return router
