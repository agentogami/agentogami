"""A run the provider refused for its account or key ends `failed` with the reason code on its `run.failed` event.

The provider answers the run's one model request with HTTP 401 `authentication_error` or HTTP 403 `permission_error` (the
shapes met live, Issue #149). The run's `run.failed` event names the class, as before (`Fatal`), and adds
`reason: "provider_auth"`, which Studio reads to say that retrying will not help. The request is sent once: no retry on the same
route. Any other failure (a bad request here) has no `reason` key at all, so its event is byte for byte what it was. Nothing of
the provider's body reaches an event.
"""

from __future__ import annotations

import json

import httpx
import pytest
import runtime_probe_tools  # noqa: F401 - compose imports `tools.modules` by path; it must be in sys.modules
from execute_harness import Rig, StreamCensus
from runtime_harness import RuntimeDb

from agentogami.kernel.gateway import Fatal

pytestmark = pytest.mark.postgres

SUSPENDED = ("This account was suspended after repeated requests were blocked by the AI provider's safety system. "
             "Please contact support.")


class Refusing(StreamCensus):
    """The anthropic wire answering every request with one HTTP error and the wire's error body."""

    def __init__(self, status: int, kind: str, message: str) -> None:
        super().__init__([])
        self._answer = (status, {"type": "error", "error": {"type": kind, "message": message}})

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await request.aread()
        self.requests.append(request)  # type: ignore[arg-type] - counted only
        status, body = self._answer
        return httpx.Response(status, json=body, request=request)


def _failed(rig: Rig, run_id: str) -> list[dict]:
    return [event["payload"] for event in rig.events(run_id) if event["type"] == "run.failed"]


@pytest.mark.parametrize(("status", "kind", "message"), [
    pytest.param(401, "authentication_error", "Invalid API key.", id="401"),
    pytest.param(403, "permission_error", SUSPENDED, id="403"),
])
def test_a_refused_account_ends_the_run_with_the_provider_auth_reason(
        runtime_db: RuntimeDb, status: int, kind: str, message: str) -> None:
    rig = Rig(runtime_db, [])
    rig.census = Refusing(status, kind, message)

    outcome = rig.execute()

    assert isinstance(outcome.error, Fatal) and outcome.error.kind == "auth"
    assert len(rig.census.requests) == 1, "an account refusal is sent once: no retry on the same route"
    run_id = outcome.lease.run_id
    [payload] = _failed(rig, run_id)
    assert payload == {"generation": outcome.lease.generation, "segment_id": outcome.lease.segment_id,
                       "error": "Fatal", "reason": "provider_auth"}
    every = json.dumps([event["payload"] for event in rig.events(run_id)])
    assert "suspended" not in every.lower() and "invalid api key" not in every.lower()


def test_another_failure_has_no_reason_key(runtime_db: RuntimeDb) -> None:
    rig = Rig(runtime_db, [])
    rig.census = Refusing(400, "invalid_request_error", "scripted refusal")

    outcome = rig.execute()

    assert isinstance(outcome.error, Fatal) and outcome.error.kind == "bad_request"
    [payload] = _failed(rig, outcome.lease.run_id)
    assert payload == {"generation": outcome.lease.generation, "segment_id": outcome.lease.segment_id, "error": "Fatal"}
