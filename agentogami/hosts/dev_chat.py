"""`agentogami run`: a chat in the terminal with the agent `agentogami dev` serves, through the host's own HTTP routes.

Run in the project folder while `agentogami dev` runs there. It reads the dev token from `.agentogami/dev-token` (never
prints it) and talks to the dev host at `--url` (default `http://127.0.0.1:8000`, a loopback address only: the token is
never sent anywhere else). Each line typed is one run of one session, so the agent keeps the conversation:

- `POST /api/sessions/{session}/runs` starts the run, and `GET /api/runs/{run_id}` is read until it ends or waits;
- a run that waits for an approval: `GET /api/approvals` gives the waiting action, which is shown (its tool, its
  description and its arguments) and asked about; the answer goes to `POST /api/approvals/{approval_id}` with the
  approval's `revision` and the `digest` of the action shown, under the dev token. The host decides it as it decides any
  person's answer (`hosts/approval_routes.py`): another digest, a stale revision or a person the rule does not admit is
  refused, and the refusal is printed. This command sets no approval any other way;
- the answer (the run's output) is printed when the run ends; a run that failed or hit a limit says so, with the
  kernel's fixed reason code or the error's class name when the run's own events carry one.

An empty line is skipped; `exit`, end of input or Ctrl+C ends the chat. A host that does not answer, or refuses the token
(dev writes a new one at each start), ends it with one line and exit 2.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from agentogami.hosts.dev import TOKEN_FILE, is_loopback

__all__ = ["DEFAULT_URL", "POLL_S", "ChatRefused", "chat"]

DEFAULT_URL = "http://127.0.0.1:8000"   # the host's default address (`HostSettings.port`), on loopback
# PROPOSED (docs/REFERENCE-PARAMETERS.md "Developer on-ramp"): how often the terminal chat reads a run while it works, the
# run stream's own retry interval (`retry: 1000` halved, so an answer shows within half a second of the run's end).
POLL_S = 0.5
REQUEST_TIMEOUT_S = 30.0  # one HTTP request to the local host
_WAITING = "waiting_approval"
_ENDED = frozenset({"completed", "failed", "cancelled", "limit_reached"})


class ChatRefused(Exception):
    """The chat cannot go on: one line for stderr, never the token."""


def _token(root: Path) -> str:
    path = root / TOKEN_FILE
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError:
        token = ""
    if not token:
        raise ChatRefused(f"no dev token in {TOKEN_FILE}: start `agentogami dev` in this folder first")
    return token


def _check_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or not is_loopback(parts.hostname):
        raise ChatRefused(f"--url must be the local dev host, such as {DEFAULT_URL}: the dev token goes nowhere else")
    return url.rstrip("/")


def _shown(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)


class _Host:
    def __init__(self, client: httpx.Client, token: str) -> None:
        self._client = client
        self._headers = {"Authorization": f"Bearer {token}"}

    def call(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            answer = self._client.request(method, path, headers=self._headers, **kwargs)
        except httpx.HTTPError:
            raise ChatRefused("the dev host does not answer: is `agentogami dev` running, at this --url?") from None
        if answer.status_code == 401:
            raise ChatRefused("the dev host refused the token: restart `agentogami dev` in this folder (each start writes "
                              "a new one) and run again")
        return answer


def _decide(host: _Host, run_id: str, asked: set[str], ask: Callable[[str], str], say: Callable[[str], None]) -> None:
    """Show each approval of `run_id` that waits and is not yet answered, ask, and send the answer to the approval route."""
    listed = host.call("GET", "/api/approvals")
    if listed.status_code != 200:
        say(f"(the approvals could not be read: HTTP {listed.status_code})")
        return
    for item in listed.json():
        if item.get("run_id") != run_id or item.get("status") != "pending" or item["approval_id"] in asked:
            continue
        asked.add(item["approval_id"])
        say(f"The agent asks to run {item['tool']}: {item.get('description') or 'no description'}")
        say(f"  arguments: {json.dumps(item.get('args') or {}, ensure_ascii=False)}")
        answer = ask("Approve? [y/N] ").strip().lower()
        decision = "approve" if answer in ("y", "yes") else "deny"
        sent = host.call("POST", f"/api/approvals/{item['approval_id']}",
                         json={"decision": decision, "revision": item["revision"], "digest": item["digest"]})
        if sent.status_code == 200:
            say("approved" if decision == "approve" else "denied")
        else:
            detail = sent.json().get("detail") if sent.headers.get("content-type", "").startswith("application/json") else None
            say(f"the host refused the answer (HTTP {sent.status_code}): {detail or 'no detail'}")


def _why_failed(host: _Host, run_id: str) -> str:
    """` (<code>)` for a failed run: the kernel's fixed reason code of its own `run.failed` event (such as
    `output_invalid` for a typed answer that never matched its schema), else the error's class name, else nothing. The
    failed run's replayed events are read once, up to a bound; a message, a provider's words or the model's text is
    never taken (`hosts/package.py:failed_run_facts` keeps a code or a class name only)."""
    from agentogami.hosts.package import MAX_EVENTS_BYTES, failed_run_facts
    from agentogami.kernel.events.registry import RUN_FAILURE_REASONS
    events = host.call("GET", f"/api/runs/{run_id}/events")
    if events.status_code != 200:
        return ""
    found = failed_run_facts(events.text[:MAX_EVENTS_BYTES], shown=RUN_FAILURE_REASONS)
    code = found.get("reason") or found.get("error")
    return f" ({code})" if code else ""


def _turn(host: _Host, session: str, words: str, ask: Callable[[str], str], say: Callable[[str], None],
          sleep: Callable[[float], None]) -> None:
    started = host.call("POST", f"/api/sessions/{session}/runs", json={"input": words, "request_key": uuid.uuid4().hex})
    if started.status_code != 202:
        say(f"the host did not start the run (HTTP {started.status_code}): {started.text[:300]}")
        return
    run_id = started.json()["run_id"]
    asked: set[str] = set()
    while True:
        result = host.call("GET", f"/api/runs/{run_id}")
        if result.status_code != 200:
            say(f"the run could not be read (HTTP {result.status_code})")
            return
        run = result.json()
        status = run["status"]
        if status == "completed":
            say(f"agent> {_shown(run['output'])}")
            return
        if status in _ENDED:
            why = f" ({run['limit_reason']})" if run.get("limit_reason") else ""
            if status == "failed" and not why:
                why = _why_failed(host, run_id)
            partial = run.get("partial")
            say(f"the run ended {status}{why}" + (f": {_shown(partial)}" if partial not in (None, "") else ""))
            return
        if status == _WAITING and run.get("pending_approvals"):
            _decide(host, run_id, asked, ask, say)
        sleep(POLL_S)


def chat(root: Path, url: str = DEFAULT_URL, *, ask: Callable[[str], str] = input, say: Callable[[str], None] = print,
         transport: httpx.BaseTransport | None = None, sleep: Callable[[float], None] = time.sleep) -> int:
    """The chat loop (the module docstring); returns the exit code, `ChatRefused` for a host that cannot be used.
    `ask`, `say`, `transport` and `sleep` are the terminal, the HTTP transport and the clock, which a test replaces."""
    base = _check_url(url)
    token = _token(root)
    session = f"terminal-{uuid.uuid4().hex[:12]}"
    with httpx.Client(base_url=base, timeout=REQUEST_TIMEOUT_S, trust_env=False, transport=transport) as client:
        host = _Host(client, token)
        say(f"Chatting with the agent at {base} (session {session}). Type exit to stop.")
        while True:
            try:
                words = ask("you> ")
            except (EOFError, KeyboardInterrupt):
                say("")
                return 0
            if words.strip().lower() in ("exit", "quit"):
                return 0
            if words.strip():
                _turn(host, session, words, ask, say, sleep)
