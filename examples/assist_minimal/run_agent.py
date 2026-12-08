"""Calling code for examples/assist_minimal: start one run on a running host, wait for it, print the answer
(work item 01.19; 02.05 and 03.29 will run it end to end).

Usage:
    python run_agent.py <base_url> <bearer_token> "How many words are in: the quick brown fox"

What the design gives, and what it does not (nothing here is invented):

* The only name this file takes from `agentogami.api` is `RunStatus` (design section 5 L465-468), to read a run's
  status. The design's rule is that clients import `agentogami.api` only (L353).
* Starting a run is `start(principal, session_id, input, request_key, supersede=False)` (design section 7.1 L543). The
  design shows no Python call that wraps it for a client. What spec 02 shows is the host route that does
  (specs/02-governed-assistant/runtime-hosts.md L67-71):
      POST /api/sessions/{session_id}/runs  {input, request_key}  -> 202 {run_id}
      GET  /api/runs/{run_id}                                    -> RunResult
  and "a bearer token maps to one Principal" (same file, L74). So this file speaks those routes with the standard
  library, and `agentogami.api` is not asked for a client class it has not been designed to have.
* OPEN (02.40 bootstrap, 02.47 client template): the design shows the host's start-up only as the comment `agentogami.api.serve(...)` in the client
  tree (L1157, `app.py`), with no parameters. This folder ships no `app.py`, because a call to `serve` would have to
  invent them. Start the host first, however spec 02 decides.
* 02.42 built the API (`agentogami/hosts/api.py`): `input` is one non-empty string, beside `request_key` and an optional
  `supersede` (a strict bool), and nothing else (no history, no principal field); the session need not exist before
  its first run: the first start opens it. The answers are 202 `{run_id}` and 200 `RunResult`.
* 02.42 built the `Authenticator` (`agentogami/hosts/auth.py`): the deploy file's `identity.tokens` maps each
  token, a secret reference, to one account and user. The operator gives the caller its token, so it is an argument
  here.
"""

import json
import sys
import time
import urllib.request

from agentogami.api import RunStatus

# Design section 5 L465-468: the nonterminal statuses. A run in any other status is finished.
_NOT_FINISHED = {RunStatus.ADMITTED, RunStatus.RUNNING}


def call(base_url: str, token: str, method: str, path: str, body: dict | None = None) -> dict:
    request = urllib.request.Request(
        base_url + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request) as response:
        return json.loads(response.read())


def run_once(base_url: str, token: str, text: str) -> dict:
    # `request_key` makes the start idempotent per (client, principal, request key) (design I10, L531): a repeat of this
    # call returns the same run.
    started = call(
        base_url, token, "POST", "/api/sessions/assist-minimal-demo/runs",
        {"input": text, "request_key": "assist-minimal-1"},
    )
    run_id = started["run_id"]
    for _ in range(240):                                    # up to two minutes, matching limits.per_run.active_time_s
        result = call(base_url, token, "GET", f"/api/runs/{run_id}")
        if RunStatus(result["status"]) not in _NOT_FINISHED:
            return result
        time.sleep(0.5)
    raise TimeoutError(f"run {run_id} did not finish")


if __name__ == "__main__":
    base_url, token, text = sys.argv[1:4]
    result = run_once(base_url, token, text)
    status = RunStatus(result["status"])
    print(status.value, result["output"])
    raise SystemExit(0 if status is RunStatus.COMPLETED else 1)
