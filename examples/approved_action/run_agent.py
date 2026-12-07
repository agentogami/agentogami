"""Calling code for examples/approved_action: a requester asks for a work order, the run pauses for approval, a
supervisor approves, the run resumes and completes (work item 01.19; 03.29 will run it end to end).

Usage:
    python run_agent.py <base_url> <requester_token> <supervisor_token>

The two tokens are two different people. agent.yaml says `not_requester: true` (design L1201), so the supervisor who
asks for the work order cannot approve their own request: the reviewer must be a second supervisor.

What the design gives, and what it does not (nothing here is invented):

* The only name this file takes from `agentogami.api` is `RunStatus` (design section 5 L465-468). The design's rule is
  that clients import `agentogami.api` only (L353).
* A run is started with `start(principal, session_id, input, request_key, supersede=False)` (design section 7.1
  L543) and continued with `resume(run_id, actor)` (L580). "The approval endpoint calls `resume` when the last
  decision arrives" (L581), so this file never resumes. The design shows no Python call that wraps these for a client.
  What the specs show are the host routes (spec 02 runtime-hosts.md L67-71; spec 03 item 03.04, L130):
      POST /api/sessions/{session_id}/runs  {input, request_key}              -> 202 {run_id}
      GET  /api/runs/{run_id}                                                -> RunResult
      GET  /api/approvals?status=pending                                     -> the reviewer's pending approvals
      POST /api/approvals/{approval_id}     {decision, revision}              -> the decision
  and "a bearer token maps to one Principal" (runtime-hosts L74). The standard library speaks these routes.
* The run's `RunResult` lists `pending_approvals` (design L477). An `Approval` has `approval_id` and `revision`
  (L448-451), and a decision names the revision it saw (03.04: "a stale revision gets 409").
* OPEN (02.40 bootstrap, 02.47 client template): the design shows the host's start-up only as the comment `agentogami.api.serve(...)` in the client
  tree (L1157, `app.py`), with no parameters. This folder ships no `app.py`, because a call to `serve` would have to
  invent them. Start the host first, however spec 02 decides.
* OPEN (02.42 API; spec 03's approval routes): the shape of the approvals list (a JSON list of Approval records is assumed), the type of `input`
  (a string is sent), and whether the session must exist before its first run are not given.
* OPEN (02.42 `Authenticator`): how a caller gets its token is the deploy config's `identity` binding (design L1222). The design
  shows no token flow, so the tokens are arguments here.
"""

import json
import sys
import time
import urllib.request
from typing import Any

from agentogami.api import RunStatus

_NOT_FINISHED = {RunStatus.ADMITTED, RunStatus.RUNNING}


def call(base_url: str, token: str, method: str, path: str, body: dict | None = None) -> Any:
    request = urllib.request.Request(
        base_url + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request) as response:
        return json.loads(response.read())


def wait_while_working(base_url: str, token: str, run_id: str) -> dict:
    for _ in range(600):                                    # up to five minutes, matching limits.per_run.active_time_s
        result = call(base_url, token, "GET", f"/api/runs/{run_id}")
        if RunStatus(result["status"]) not in _NOT_FINISHED:
            return result
        time.sleep(0.5)
    raise TimeoutError(f"run {run_id} is still working")


def run_with_approval(base_url: str, requester_token: str, supervisor_token: str) -> dict:
    started = call(
        base_url, requester_token, "POST", "/api/sessions/approved-action-demo/runs",
        {"input": "Open a high priority work order for asset A-17: the pump is leaking.",
         "request_key": "approved-action-1"},
    )
    run_id = started["run_id"]

    paused = wait_while_working(base_url, requester_token, run_id)
    if RunStatus(paused["status"]) is not RunStatus.WAITING_APPROVAL:
        return paused                                       # answered without asking, or stopped

    # The reviewer sees the call as `describe` wrote it (tools.py), and decides it. A caller sends a decision and the
    # revision it saw, never arguments or history (design I11, L532).
    for approval in call(base_url, supervisor_token, "GET", "/api/approvals?status=pending"):
        if approval["approval_id"] in paused["pending_approvals"]:
            call(
                base_url, supervisor_token, "POST", f"/api/approvals/{approval['approval_id']}",
                {"decision": "approve", "revision": approval["revision"]},
            )
    # The last decision resumed the run (design L581). It ends `completed` with the work order created.
    return wait_while_working(base_url, requester_token, run_id)


if __name__ == "__main__":
    base_url, requester_token, supervisor_token = sys.argv[1:4]
    result = run_with_approval(base_url, requester_token, supervisor_token)
    status = RunStatus(result["status"])
    print(status.value, result["output"])
    raise SystemExit(0 if status is RunStatus.COMPLETED else 1)
