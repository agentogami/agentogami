"""T02.56: A1 complete on Postgres (gateway-budget.md section 5 row 02.56, section 6 A1, section 7; design section
13.2 L1364 A1, I2 L523, section 7.2 L589-603, section 9.3, section 12.5 L1295 "Census").

Every provider HTTP request is admitted by the gateway and matches exactly one attempt record by attempt ID; equal
totals do not count. Proved through real runs: the real `Composer`, runtime's `execute` on Postgres, and the census
transport as the only fake (`CensusRig`: execute_harness's `Rig` on the shared `CensusTransport`, the main role with a
fallback). The census is `agentogami.testing.census.model_census`, the check 02.01's reference kernel calls for the
red-board case (`tests/conformance/test_a1_model_census.py`).

Which legs share a run (a cut stream fails its run and a text answer ends one, so the legs are split):
- run 1: the main path (a tool call), a 529 and the gateway's retry, then a rate limit that switches to the fallback;
- run 2: a malformed output (tool arguments that do not parse) that the SDK re-asks: the ported `test_fr_bad_args`;
- run 3: a stream cut after 2 deltas, again and again (P42, retried like any transient failure, so five
  requests over the main model and its fallback), whose attempts hold their bounds;
- runs 4 and 5: a viewer that leaves mid-stream, against the same run with no viewer.
Runtime streams every model request, so every leg is a stream too. Each run prints the evidence line that
gateway-budget.md section 7 asks for: `HTTP requests N, reservations N, mismatches 0`.

Pattern from hermes-agent@0a374d167 tests/e2e/core/history/test_transcript_ledger.py (L128-133, the `stream_faults`
scenario: a stream dropped mid-reply, then a 500 and its retry, scripted on `FakeLLMServer`) and
tests/e2e/core/history/_helpers.py:assert_usage_matches (L299-316: what the provider billed equals what the store
accounts for, "no double count, no drop"), with changes: requests and attempt records are matched one to one by
attempt ID, not compared as totals (design section 12.5).
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

# The runtime tests' harness (pytest puts a test folder on `sys.path` only while it collects that folder).
_RUNTIME_TESTS = str(Path(__file__).resolve().parents[1] / "runtime")
if _RUNTIME_TESTS not in sys.path:
    sys.path.insert(0, _RUNTIME_TESTS)

import runtime_probe_tools  # noqa: E402, F401 - compose imports `tools.modules` by path; it must be in sys.modules
from execute_harness import LOOK, Outcome, RecordingDeltas, Rig, spec  # noqa: E402
from compose_harness import DEV_YAML  # noqa: E402, I001 - on sys.path once execute_harness is imported
from pydantic_ai.messages import ModelResponse, RetryPromptPart  # noqa: E402
from runtime_harness import RuntimeDb, migrated_runtime_db  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncEngine  # noqa: E402

from agentogami.contracts import AgentSpec, Cost, ReservationPurpose, Scope  # noqa: E402
from agentogami.kernel.compose import DeploySpec, load_deploy  # noqa: E402
from agentogami.kernel.events.deltas import Delta  # noqa: E402
from agentogami.kernel.runtime import RunLease  # noqa: E402
from agentogami.kernel.state import SqlUnitOfWorkFactory  # noqa: E402
from agentogami.testing.census import (  # noqa: E402
    CensusAttempt,
    CensusRequest,
    CensusTransport,
    Cut,
    Error,
    Labelled,
    ModelCensus,
    Reply,
    RequestToolResult,
    SentRequest,
    Text,
    ToolCall,
    model_census,
)
from agentogami.testing.db import PgSchema  # noqa: E402

MAIN_MODEL = "claude-sonnet-4-6"
FALLBACK_MODEL = "claude-haiku-5"
TAIL = "Volatile state: stage interview, briefing draft, needs: goal."
"""What the client's volatile port returns for the request tail (02.56 round 2)."""
CHEAP = {"currency": "USD", "input": 100_000, "output": 500_000, "cache_read": 10_000, "cache_write": 200_000}


@pytest.fixture(scope="module")
def runtime_db(pg_schema: PgSchema) -> Iterator[RuntimeDb]:
    """A schema of its own for this test module (the runtime tests' fixture, `tests/kernel/runtime/conftest.py`)."""
    yield from migrated_runtime_db(pg_schema)


def fallback_deploy() -> DeploySpec:
    """The example's deploy file with a second model on its provider, the main role's fallback, at its own prices
    (as tests/kernel/compose/test_assemble.py's fallback test writes it)."""
    raw = load_deploy(DEV_YAML).model_dump(mode="json")
    models = raw["providers"]["anthropic"]["models"]
    models[FALLBACK_MODEL] = {**models[MAIN_MODEL], "prices": CHEAP}
    return DeploySpec.model_validate(raw)


def fallback_spec() -> AgentSpec:
    """The probe agent (`execute_harness.spec`), its main role with the fallback."""
    raw = spec().model_dump(mode="json")
    raw["models"]["main"]["fallback"] = [f"anthropic:{FALLBACK_MODEL}"]
    return AgentSpec.model_validate(raw)


@dataclass
class CensusRig(Rig):
    """`Rig` on the shared census transport: `replies` (`Text`, `Cut`, `Error`, `ToolCall`, each optionally
    `Labelled`) on the anthropic wire, the agent with a fallback on its main role, deployed with that model."""

    replies: list[Reply] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.census = CensusTransport("anthropic", self.replies)  # type: ignore[assignment]
        self.agent = fallback_spec() if self.agent is None else self.agent
        self.deploy = fallback_deploy() if self.deploy is None else self.deploy


def census_of(rig: CensusRig, run_id: str) -> ModelCensus:
    """The A1 census of `run_id`: the rig's transport against the run's attempt records, read in the run's scope."""
    scope = Scope(client_id=rig.client_id, tenant_id=rig.principal().tenant_id)
    transport = rig.census
    assert isinstance(transport, CensusTransport)
    return rig.db.run(lambda engine: model_census(SqlUnitOfWorkFactory(engine), scope, run_id, transport))


def evidence(census: ModelCensus) -> str:
    """The evidence line (gateway-budget.md section 7), printed for the report and returned for the assertion."""
    line = census.summary()
    print(line)
    return line


def held_whole(attempt: CensusAttempt) -> bool:
    """The attempt holds its whole bound and nothing settled it (unknown usage keeps the hold)."""
    return attempt.held == attempt.reserved and attempt.actual is None and attempt.reserved.amount > 0


def settled(attempt: CensusAttempt) -> bool:
    """The attempt was settled from the usage its response reported: nothing held, an actual above 0."""
    return attempt.held.amount == 0 and attempt.actual is not None and attempt.actual.amount > 0


# --------------------------------------------------------------------------------------------
# The census through real runs
# --------------------------------------------------------------------------------------------


@pytest.mark.postgres
def test_a1_every_request_matches_one_attempt_on_a_real_run(runtime_db: RuntimeDb) -> None:
    """The main path (a tool call), then a request whose first attempt meets a 529 (overloaded: retried on the same
    model, design section 7.2 step 6) and whose retry meets a rate limit (switched to the fallback at once):
    four HTTP requests, four attempt records, matched one to one by attempt ID, each admitted as its purpose and
    sent to the model it records. The two failed attempts keep their holds (no recorded source says
    this provider's errors are free)."""
    rig = CensusRig(runtime_db, [], replies=[
        Labelled("main", ToolCall(LOOK, {"key": "a"})),
        Labelled("529", Error(529, "Overloaded", retry_after="0.01")),
        Labelled("rate_limit", Error(429, "rate limit exceeded")),
        Labelled("fallback", Text("The answer is a.")),
    ])
    outcome = rig.execute()

    assert outcome.error is None
    run_id = outcome.lease.run_id
    run = runtime_db.run_row(run_id)
    assert (run["status"], run["result"]) == ("completed", "The answer is a.")
    assert [key for _, key in rig.probe.looked] == ["a"]
    census = census_of(rig, run_id)
    assert evidence(census) == "HTTP requests 4, reservations 4, mismatches 0"
    assert census.mismatches() == []
    assert sorted(r.attempt_id for r in census.http_requests) == sorted(a.attempt_id for a in census.attempts)
    assert len({r.attempt_id for r in census.http_requests}) == len(census.http_requests)  # one each
    legs = ["main", "529", "rate_limit", "fallback"]
    assert [census.attempt_for(leg).purpose for leg in legs] == [
        ReservationPurpose.MAIN, ReservationPurpose.MAIN, ReservationPurpose.RETRY, ReservationPurpose.FALLBACK,
    ]
    assert [census.attempt_for(leg).model for leg in legs] == [MAIN_MODEL, MAIN_MODEL, MAIN_MODEL, FALLBACK_MODEL]
    assert [request.model for request in census.http_requests] == [MAIN_MODEL, MAIN_MODEL, MAIN_MODEL, FALLBACK_MODEL]
    assert [request.label for request in census.http_requests] == legs
    assert settled(census.attempt_for("main")) and settled(census.attempt_for("fallback"))
    assert held_whole(census.attempt_for("529")) and held_whole(census.attempt_for("rate_limit"))


@pytest.mark.postgres
def test_a1_output_retry_is_its_own_attempt(runtime_db: RuntimeDb) -> None:
    """Ported from tests/test_fr_bad_args.py::test_he_example_the_model_sees_the_error_and_answers: the model calls a
    tool with arguments that do not parse (`{"key":`); the SDK re-asks it with the error (a `RetryPromptPart`), and it
    answers. The re-ask is a request of its own, admitted as an attempt of its own with the purpose `output_retry`
    (design section 7.2 L591: "the SDK's own output-validation retries"; section 9.4 L958), and the bad call never
    runs. Changes from the legacy test: the kernel's run and its census, not the legacy loop's message count."""
    rig = CensusRig(runtime_db, [], replies=[
        Labelled("malformed_output", ToolCall(LOOK, '{"key":')),
        Labelled("output_retry", Text("The answer is 12.")),
    ])
    outcome = rig.execute()

    assert outcome.error is None
    run_id = outcome.lease.run_id
    run = runtime_db.run_row(run_id)
    assert (run["status"], run["result"]) == ("completed", "The answer is 12.")
    assert rig.probe.looked == []  # the bad call never ran
    [retry] = [part for message in rig.stored(run_id) for part in message.parts if isinstance(part, RetryPromptPart)]
    assert retry.tool_name == LOOK  # the model saw the error for its call
    census = census_of(rig, run_id)
    assert evidence(census) == "HTTP requests 2, reservations 2, mismatches 0"
    bad, again = census.attempt_for("malformed_output"), census.attempt_for("output_retry")
    assert (bad.purpose, again.purpose) == (ReservationPurpose.MAIN, ReservationPurpose.OUTPUT_RETRY)
    assert bad.attempt_id != again.attempt_id
    assert settled(bad) and settled(again)


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("first", "shape"),
    [
        pytest.param(ToolCall(LOOK, '{"key":'), "retry", id="malformed-tool-arguments"),
        pytest.param(Text("", no_content=True), "empty", id="empty-response"),
    ],
)
def test_a1_a_reask_stays_output_retry_under_the_request_tail(runtime_db: RuntimeDb, first: Reply, shape: str) -> None:
    """02.56 round 2: the client has a volatile port (compose's `volatile`, 02.97), so the request tail adds a user part
    with its text to the last request of every model request, a re-ask included (`context/tail.py:with_tail`). What the
    gateway is handed is that copy, so a re-ask is not told by its last request carrying no user prompt: the SDK's
    re-ask of malformed tool arguments reaches it as `[RetryPromptPart, UserPromptPart(tail)]` and its re-ask of an
    empty response as `[UserPromptPart(tail)]` after a response with no parts. Both are admitted as `output_retry`."""
    calls: list[str] = []

    async def volatile(identity: Any, messages: Any) -> str:
        calls.append(identity.run_id)
        return TAIL

    rig = CensusRig(runtime_db, [], replies=[Labelled("first", first), Labelled("reask", Text("The answer is 12."))],
                    volatile=volatile)
    outcome = rig.execute()

    assert outcome.error is None
    run_id = outcome.lease.run_id
    run = runtime_db.run_row(run_id)
    assert (run["status"], run["result"]) == ("completed", "The answer is 12.")
    assert rig.probe.looked == []  # the bad call never ran
    assert calls == [run_id, run_id]  # the port was asked before each request
    stored = rig.stored(run_id)
    shapes = [(type(message).__name__, [type(part).__name__ for part in message.parts]) for message in stored]
    if shape == "retry":
        assert any(isinstance(part, RetryPromptPart) for message in stored for part in message.parts), shapes
    else:
        assert any(isinstance(message, ModelResponse) and not message.parts for message in stored), shapes  # empty
    census = census_of(rig, run_id)
    assert evidence(census) == "HTTP requests 2, reservations 2, mismatches 0"
    assert all(TAIL in request.sent.body.decode() for request in census.http_requests)  # the tail rode on both
    assert [census.attempt_for(leg).purpose for leg in ("first", "reask")] == [
        ReservationPurpose.MAIN, ReservationPurpose.OUTPUT_RETRY,
    ]


@pytest.mark.postgres
def test_a1_abandoned_stream_holds_its_bound(runtime_db: RuntimeDb) -> None:
    """A stream the transport cuts after 2 deltas: its final usage never came, so its attempt holds its whole
    bound (design section 9.3), and the run's held usage counts it. P42 / a cut after the stream
    opened is retried by 's rule, so the cut is scripted five times (the rig's main role has a fallback): two
    attempts on the main model, a switch to the fallback, and two more attempts there. Five HTTP requests, five
    attempt records, matched one to one by attempt ID, every one held at its whole bound, and the run fails on the
    last cut's own error (runtime, 02.33). The viewer saw the first cut's two deltas only: the retries are read
    inside the gateway."""
    legs = [f"stream_cut_{n}" for n in range(5)]
    rig = CensusRig(runtime_db, [], replies=[
        Labelled(leg, Cut("a partial reply that the network cut", after_deltas=2, read_timeout=True)) for leg in legs
    ])
    outcome = rig.execute()

    assert isinstance(outcome.error, httpx.ReadTimeout)
    run_id = outcome.lease.run_id
    assert runtime_db.run_row(run_id)["status"] == "failed"
    published = [call[2].text for call in rig.deltas.calls if call[0] == "publish"]
    assert "".join(published) == "a partial reply "  # two deltas of 8 characters, then the cut
    census = census_of(rig, run_id)
    assert evidence(census) == "HTTP requests 5, reservations 5, mismatches 0"
    cuts = [census.attempt_for(leg) for leg in legs]
    assert [cut.purpose for cut in cuts] == [
        ReservationPurpose.MAIN, ReservationPurpose.RETRY, ReservationPurpose.FALLBACK, ReservationPurpose.RETRY,
        ReservationPurpose.RETRY,
    ]
    assert [cut.model for cut in cuts] == [MAIN_MODEL, MAIN_MODEL, FALLBACK_MODEL, FALLBACK_MODEL, FALLBACK_MODEL]
    assert all(held_whole(cut) for cut in cuts)  # an abandoned stream holds its bound until settled
    result = rig.result(run_id)
    assert result.usage.held.amount >= sum(cut.reserved.amount for cut in cuts)
    assert result.usage.settled == Cost(amount=0, currency=cuts[0].reserved.currency)


class ViewerCount(RecordingDeltas):
    """The recording delta channel, with the number of viewers subscribed to the run at each publish."""

    def __init__(self) -> None:
        super().__init__()
        self.viewers_at_publish: list[int] = []

    def publish(self, run_id: str, delta: Delta, *, owner: tuple[int, str] | None = None) -> None:
        self.viewers_at_publish.append(self.subscribers(run_id))
        super().publish(run_id, delta, owner=owner)


@pytest.mark.postgres
def test_a1_viewer_disconnect_changes_no_accounting(runtime_db: RuntimeDb) -> None:
    """A viewer subscribed to the run leaves after its first delta (closes the page), while the stream runs: the
    worker reads the stream to its end, the run completes, and its attempt records and usage equal those of the
    same run with no viewer (design section 7.2 L602 and section 7.8 L760: viewers only subscribe to the
    `DeltaChannel`, so a viewer never stops the worker's stream)."""
    # Long enough that the channel's 64-character hold-back releases deltas while the stream runs, and slow
    # enough that the viewer leaves before it ends (test_streaming.py's `test_viewer_leaving_never_stops_the_stream`).
    answer = " ".join(f"word{number}" for number in range(40))

    def reply() -> list[Reply]:
        return [Labelled("viewer_disconnect", Text(answer, input_tokens=120, output_tokens=30, delay=0.01))]

    alone = CensusRig(runtime_db, [], replies=reply())
    alone_outcome = alone.execute()
    watched = CensusRig(runtime_db, [], replies=reply(), deltas=ViewerCount())
    seen: list[Any] = []
    reader: dict[str, asyncio.Task[None]] = {}

    async def viewer_joins(lease: RunLease) -> None:
        subscribed = asyncio.Event()

        async def watch() -> None:
            async with watched.deltas.subscribe(lease.run_id) as feed:
                subscribed.set()
                async for item in feed:
                    seen.append(item)
                    break  # the viewer leaves after its first delta

        reader["task"] = asyncio.get_running_loop().create_task(watch())
        await asyncio.wait_for(subscribed.wait(), timeout=10)

    async def go(engine: AsyncEngine) -> Outcome:
        async with httpx.AsyncClient(transport=watched.census) as http_client:
            runtime = await watched.wired(engine, http_client)
            outcome = await watched.start_and_execute(runtime, before_execute=viewer_joins)
            await asyncio.wait_for(reader["task"], timeout=10)
        return outcome

    watched_outcome = runtime_db.run(go)

    assert alone_outcome.error is None and watched_outcome.error is None
    [first] = seen
    assert isinstance(first, Delta) and answer.startswith(first.text)
    counts = watched.deltas.viewers_at_publish  # type: ignore[attr-defined]
    assert counts[0] == 1 and counts[-1] == 0, "the viewer left while the stream ran"
    runs = {"alone": alone_outcome.lease.run_id, "watched": watched_outcome.lease.run_id}
    for run_id in runs.values():
        run = runtime_db.run_row(run_id)
        assert (run["status"], run["result"]) == ("completed", answer)
    censuses = {"alone": census_of(alone, runs["alone"]), "watched": census_of(watched, runs["watched"])}
    for census in censuses.values():
        assert evidence(census) == "HTTP requests 1, reservations 1, mismatches 0"

    def accounting(census: ModelCensus) -> list[tuple[Any, ...]]:
        return [(a.purpose, a.model, a.reserved, a.held, a.actual) for a in census.attempts]

    assert accounting(censuses["watched"]) == accounting(censuses["alone"])
    assert settled(censuses["watched"].attempt_for("viewer_disconnect"))
    assert alone.result(runs["alone"]).usage == watched.result(runs["watched"]).usage


# --------------------------------------------------------------------------------------------
# The check itself
# --------------------------------------------------------------------------------------------


def _request(*attempt_ids: str, label: str | None = None) -> CensusRequest:
    headers = tuple(("x-agentogami-attempt-id", attempt_id) for attempt_id in attempt_ids)
    sent = SentRequest(method="POST", url="https://census.invalid/v1/messages", headers=headers, body=b'{"model": "m"}')
    return CensusRequest(sent, label)


def _attempt(attempt_id: str) -> CensusAttempt:
    bound = Cost(amount=2_500, currency="USD")
    return CensusAttempt(
        attempt_id=attempt_id, purpose=ReservationPurpose.MAIN, model="m", reserved=bound, held=bound, actual=None,
    )


def test_model_census_detects_an_unmatched_request() -> None:
    """The check is not vacuous: matched by attempt ID, never by totals (design section 12.5 L1295). Two requests
    and two attempts that do not match are reported although the totals are equal; so are a reservation whose
    request was sent twice, a request with no attempt ID, and a reservation with no request. A label the census
    cannot match to exactly one attempt raises."""
    clean = ModelCensus([_request("a", label="first"), _request("b")], [_attempt("a"), _attempt("b")])
    assert clean.mismatches() == []
    assert clean.summary() == "HTTP requests 2, reservations 2, mismatches 0"
    assert clean.attempt_for("first").attempt_id == "a"

    unmatched = ModelCensus([_request("a"), _request("x", label="stray")], [_attempt("a"), _attempt("b")])
    assert unmatched.mismatches() == [
        "request 1 carries attempt x, which no reservation records",
        "reservation b has no request",
    ]
    assert unmatched.summary() == "HTTP requests 2, reservations 2, mismatches 2"
    with pytest.raises(LookupError, match="stray"):
        unmatched.attempt_for("stray")

    twice = ModelCensus([_request("a", label="again"), _request("a", label="again")], [_attempt("a")])
    assert twice.mismatches() == ["request 1 repeats attempt a: a second request on one reservation"]
    with pytest.raises(LookupError, match="again"):
        twice.attempt_for("again")

    headless = ModelCensus([_request(), _request("a", "b")], [_attempt("a")])
    assert headless.mismatches() == [
        "request 0 carries 0 attempt IDs, not one",
        "request 1 carries 2 attempt IDs, not one",
        "reservation a has no request",
    ]
    assert [request.attempt_id for request in headless.http_requests] == [None, None]
    with pytest.raises(LookupError, match="absent"):
        clean.attempt_for("absent")


def test_a_recorded_request_never_prints_its_keys() -> None:
    """02.56 review F4: the census records each request's headers, which hold the provider key (`x-api-key` on the
    anthropic wire, `authorization` on the openai wire), and 02.01 hands `model_census` to every client's CI. A failing
    assertion prints the objects it compares and a traceback with `-l` prints locals, so no record prints its headers:
    not the request, not the census request that holds it, not the census that holds those. The values are still
    there for a test that reads them (`SentRequest.header`)."""
    key = "sk-live-0123456789abcdef"
    headers = (("x-api-key", key), ("authorization", f"Bearer {key}"), ("x-agentogami-attempt-id", "a"))
    sent = SentRequest(method="POST", url="https://census.invalid/v1/messages", headers=headers, body=b'{"model": "m"}')
    request = CensusRequest(sent, "first")
    census = ModelCensus([request], [_attempt("a")])

    for record in (sent, request, census):
        assert key not in repr(record) and key not in str(record)
    assert sent.header("x-api-key") == (key,) and sent.header("Authorization") == (f"Bearer {key}",)
    assert request.attempt_id == "a"
    assert sent == SentRequest(method="POST", url=sent.url, headers=headers, body=sent.body)  # still compared whole


def test_a_census_request_gives_its_tool_results_and_when_it_was_sent() -> None:
    """02.01 (A6's audit case, design section 4.6): a request names the tool results its body carries back to the
    model, on either wire, and when the transport received it, read by the transport's `stamp`. With no stamp the
    census makes no time up, and a body it cannot read is an error, never "no results"."""
    on_anthropic = {"model": "m", "messages": [
        {"role": "user", "content": "look up order o-1"},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "toolu_1", "name": "lookup_order", "input": {}}]},
        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "found"}]},
    ]}
    on_openai = {"model": "m", "messages": [
        {"role": "user", "content": "look up order o-1"},
        {"role": "assistant", "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "lookup_order", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "call_1", "content": "found"},
    ]}
    at = datetime(2026, 10, 13, 12, 0, tzinfo=timezone.utc)

    async def stamp() -> datetime:
        return at

    transport = CensusTransport("anthropic", [Text("Done.")], stamp=stamp)

    async def send() -> None:
        async with httpx.AsyncClient(transport=transport) as client:
            await client.post("https://census.invalid/v1/messages", json=on_anthropic)

    asyncio.run(send())
    stamped = CensusRequest(transport.requests[0])
    assert stamped.sent_at == at
    assert stamped.tool_results == (RequestToolResult("toolu_1"),)

    unstamped = CensusRequest(SentRequest(
        method="POST", url="https://census.invalid/v1/chat/completions", headers=(), body=json.dumps(on_openai).encode(),
    ))
    assert unstamped.tool_results == (RequestToolResult("call_1"),)
    with pytest.raises(ValueError, match="no stamp"):
        unstamped.sent_at  # noqa: B018 - the property raises
    unreadable = CensusRequest(SentRequest(method="POST", url="https://census.invalid/v1/messages", headers=(), body=b"{}"))
    with pytest.raises(ValueError, match="no messages list"):
        unreadable.tool_results  # noqa: B018 - the property raises
