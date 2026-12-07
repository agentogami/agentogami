"""What a request states is recorded with it, rendered where it was made, and stated again only when it changes.

Unit level on `context/tail.py`'s own rules (no model, no database): the record a request keeps, its rendering, which sections a
later request states, the status block's bands, and the line for a section that is gone.
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from pydantic_ai.messages import ModelRequest, ToolReturnPart, UserPromptPart

from agentogami.contracts import Cost
from agentogami.kernel.budget import Remaining
from agentogami.kernel.context.tail import (
    REPLACES, STATUS_BANDS, StatusLine, _due, _is_closing, _keyed, _last_stated, _record, status_band, with_stated,
)
from agentogami.kernel.context.volatile import Section
from agentogami.kernel.events.stated import TAIL_KEY, stated_texts

NEEDS, NEXT, FILES = "## Needs captured so far\n- [S1] Answer FAQs", "## Next move\nNext: record the hours.", "## Project files\nneeds 1"
WORKSPACE = "\n\n".join((NEEDS, NEXT, FILES))


def _sections(*texts):
    """Typed sections (review 1 finding 3), as a client returns them: (name, text)."""
    def name(text):
        return "needs" if text.startswith("## Needs") else "files" if text.startswith("## Project files") else "next"
    return _keyed([Section(name(text), text, step=text.startswith("## Next")) for text in texts])[0]
LIMITS = SimpleNamespace(spend=10_000_000, model_requests=40, tool_calls=80, active_time_s=600.0)


def left(cost=10_000_000, requests=40, calls=80, time=600.0):
    return Remaining(time_left_s=time, cost_left=Cost(amount=cost, currency="USD"), model_requests_left=requests,
                     tool_calls_left=calls)


def stated(request, items, run="run_1"):
    request.metadata = _record(request, items, run)
    return request


def test_typed_sections_are_keyed_by_their_names_and_marked_for_tool_steps():
    items, step = _keyed([Section("needs", NEEDS), Section("next", NEXT, step=True), Section("next", "## Next move\nAgain.")])
    assert [key for key, _ in items] == ["7:needs", "7:next", "7:next#2"] and step == {"7:next"}


def test_a_request_keeps_its_record_and_every_copy_renders_it_at_its_end_once():
    request = stated(ModelRequest(parts=[ToolReturnPart("t", "ok", tool_call_id="c1")]), _sections(NEEDS, NEXT, FILES))
    assert request.parts[-1].part_kind == "tool-return", "the stored parts are not touched"
    assert stated_texts(request) == [WORKSPACE], "layer 7 is one block, as it was sent before "
    [rendered] = with_stated([request])
    assert [part.content for part in rendered.parts[1:]] == [WORKSPACE]
    assert with_stated([rendered])[0] is rendered, "a request that already carries its statements is left as it is"
    assert TAIL_KEY in request.metadata and request.metadata[TAIL_KEY]["run"] == "run_1"


def test_only_a_changed_section_is_stated_again_and_a_gone_one_is_closed():
    first = stated(ModelRequest(parts=[UserPromptPart("Help")]), _sections(NEEDS, NEXT, FILES))
    same = _due(_sections(NEEDS, NEXT, FILES), _last_stated([first]), "run_1")
    assert same == [], "nothing changed: nothing is stated"
    moved = _sections(NEEDS, "## Next move\nNext: ask the client for the menu.", FILES)
    assert [key for key, _ in _due(moved, _last_stated([first]), "run_1")] == ["7:next"]
    without = _sections(NEEDS, FILES)
    [(key, text)] = _due(without, _last_stated([first]), "run_1")
    assert key == "7:next" and text.startswith("## Next move\n(Nothing under this heading now")
    closed = stated(ModelRequest(parts=[UserPromptPart("And?")]), [(key, text)])
    assert _due(without, _last_stated([first, closed]), "run_1") == [], "closed once, not again"


def test_a_section_with_no_heading_gets_its_closing_line_too():
    first = stated(ModelRequest(parts=[UserPromptPart("Help")]), [("7:client", "Stage: interview, after 3 messages.")])
    [(key, text)] = _due([], _last_stated([first]), "run_1")
    assert key == "7:client" and text == '(The earlier note that began "Stage: interview, after 3 messages." no longer applies.)'


def test_on_a_tool_step_only_the_step_sections_are_stated():
    first = stated(ModelRequest(parts=[UserPromptPart("Help")]), _sections(NEEDS, NEXT, FILES))
    later = _sections("## Needs captured so far\n- [S1] Answer FAQs\n- [S2] Fast", "## Next move\nNext: build.", FILES)
    held = frozenset({"7:next"})
    assert [key for key, _ in _due(later, _last_stated([first]), "run_1", held=held)] == ["7:next"]
    assert [key for key, _ in _due(later, _last_stated([first]), "run_1")] == ["7:needs", "7:next"], "the next turn states both"


def test_the_status_block_is_stated_on_a_runs_first_request_and_again_only_past_a_band():
    def status(remaining):
        return StatusLine("[status block: what this run had left when this was read, before the request it follows; stated again when a limit falls past 50, 25 or 10 percent of it]\n- cost: x", status_band(remaining, LIMITS))
    assert STATUS_BANDS == (50, 25, 10)
    first = stated(ModelRequest(parts=[UserPromptPart("Help")]), [("status", status(left()))])
    assert _due([("status", status(left(cost=9_000_000)))], _last_stated([first]), "run_1") == [], "same band, same run"
    assert _due([("status", status(left(requests=19)))], _last_stated([first]), "run_1"), "below 50% of the requests"
    assert _due([("status", status(left()))], _last_stated([first]), "run_2"), "a new run states it on its first request"
    assert status_band(left(calls=7), LIMITS) == 3 and status_band(left(), LIMITS) == 0


def test_one_tail_shared_by_concurrent_runs_keeps_each_runs_step_sections_and_handled_request():
    """review 1 finding 8: an engine, and its capabilities, can serve several runs at once (`hosts/spec_routing.py`
    caches assembled engines), so `RequestTail` keeps no state of a run on itself. Two runs whose clients mark different
    sections for tool steps state their own tool steps at the same time, each by its own marks, and each run's request is the
    one the SDK hook leaves alone in that run."""
    import asyncio
    from datetime import timedelta

    from agentogami.contracts import Limits, Principal, PrincipalKind, RunDeps, RunIdentity, RunScope
    from agentogami.kernel.context.tail import RequestTail

    class _Stop:
        def is_set(self):
            return False

        def reason(self):
            return None

        def set(self, reason):
            raise AssertionError(reason)

    def deps(run_id):
        identity = RunIdentity(
            principal=Principal(client_id="c1", tenant_id="t1", subject_id="u1", kind=PrincipalKind.USER, scopes=frozenset()),
            acting_as=None, session_id="s-" + run_id, run_id=run_id, segment_id="g-" + run_id, root_run_id=run_id,
            parent_run_id=None, policy_revision=0, generation=1)
        scope = RunScope(allowed_tools=frozenset(), limits=Limits(model_requests=40, tool_calls=80, active_time_s=600.0,
                         policy_denials=3, spend=10_000_000), depth=0, deadline=datetime.now(timezone.utc) + timedelta(hours=1))
        return RunDeps(identity=identity, scope=scope, stop=_Stop())

    turn = {"a": 0, "b": 0}
    arrived, pairs = [], [asyncio.Event(), asyncio.Event()]   # the first requests, then the tool steps

    async def volatile(identity, messages):
        run, version = identity.run_id, turn[identity.run_id]
        return [Section("needs", f"## Needs\n{run} {version}", step=(run == "b")),
                Section("next", f"## Next move\n{run} {version}", step=(run == "a"))]

    async def status(deps):
        # the kernel's layer-8 read awaits the database: here both runs' reads overlap, after both clients answered
        arrived.append(deps.identity.run_id)
        both = pairs[(len(arrived) - 1) // 2]
        if len(arrived) % 2 == 0:
            both.set()
        await both.wait()
        return []

    tail = RequestTail(volatile=volatile, status=status)

    async def first(run):
        request = ModelRequest(parts=[UserPromptPart("Help")])
        await tail.state_request(deps(run), [], request)
        return request

    async def tool_step(run, history):
        turn[run] = 1
        request = ModelRequest(parts=[ToolReturnPart("lookup", "found", tool_call_id="c1")])
        await tail.state_request(deps(run), history, request)
        return request

    async def go():
        a, b = await asyncio.gather(first("a"), first("b"))
        a_step, b_step = await asyncio.gather(tool_step("a", [a]), tool_step("b", [b]))
        return a_step, b_step

    a_step, b_step = asyncio.run(go())
    # each run states its own step section, again (so with the fixed line that it replaces its earlier statement)
    assert stated_texts(a_step) == ["## Next move\n" + REPLACES + "\na 1"], "run a states its own step section"
    assert stated_texts(b_step) == ["## Needs\n" + REPLACES + "\nb 1"], "run b states its own: the runs' reads overlapped"


def test_two_merged_requests_keep_each_items_own_run_and_band():
    """When the runtime merges two requests that both stated something (a
    run's last stored request and the next run's first), each item keeps the run that stated it, and the status block its
    band, so the next run still states its own status block."""
    from agentogami.kernel.events.stated import merged_requests
    a = ModelRequest(parts=[ToolReturnPart("t", "ok", tool_call_id="c")],
                     metadata={TAIL_KEY: {"run": "run_A", "items": [["status", "[status block: A]"]], "band": 2}})
    b = ModelRequest(parts=[UserPromptPart("hi")], metadata={TAIL_KEY: {"run": "run_B", "items": [["7:client", "x"]]}})
    [merged] = merged_requests([a, b])
    stated_now = _last_stated([merged])
    assert (stated_now["status"].run, stated_now["status"].band) == ("run_A", 2)
    assert stated_now["7:client"].run == "run_B"
    assert [key for key, _ in _due([("status", StatusLine("[status block: B]", 0)), ("7:client", "x")], stated_now,
                                   "run_B")] == ["status"], "run B states its own status block"


def _protected(latest, approvals):
    """A protected context as `tail._protected_block` makes it: versioned by its approval and operation rows only."""
    import hashlib
    import json
    from agentogami.kernel.context.tail import protected_update
    from agentogami.kernel.events.stated import VersionedText
    rows = {"pending approval": approvals, "unresolved operation": []}
    version = hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()[:16]
    return VersionedText("[protected context: current scoped records]\n" + json.dumps({"latest_input": latest, **rows}),
                         version, fields=rows, update=protected_update)


def test_after_a_summary_a_new_approval_and_its_resolution_reach_the_model_as_protected_updates():
    """The protected context stated once after a summary is not stated
    again for a new latest input, but a new pending approval is stated as an update with the changed rows, and its
    resolution (no longer pending) as an update too."""
    first = stated(ModelRequest(parts=[UserPromptPart("t1")]), [("protected", _protected("turn 1", []))], run="run1")
    assert _due([("protected", _protected("turn 2", []))], _last_stated([first]), "run2") == [], "a new input alone"
    pending = [{"approval_id": "ap1", "status": "pending"}]
    [(key, update)] = _due([("protected", _protected("turn 2", pending))], _last_stated([first]), "run2")
    assert key == "protected" and update.startswith("[protected context update:") and '"ap1"' in update
    assert "turn 2" not in update, "the latest input is not restated"
    second = stated(ModelRequest(parts=[UserPromptPart("t2")]), [(key, update)], run="run2")
    [(_, resolved)] = _due([("protected", _protected("turn 3", []))], _last_stated([first, second]), "run3")
    assert resolved.startswith("[protected context update:") and '"pending approval": []' in resolved


def test_a_second_summary_freezes_no_versioned_statement_so_it_is_stated_once_whole():
    """At a second summary, a statement with a version (the protected context, a task brief) is not
    frozen as plain text: the item rule states it whole once after the summary, with its version, instead of the frozen copy
    plus a whole statement."""
    from agentogami.kernel.context.tail import _frozen
    before = _last_stated([stated(ModelRequest(parts=[UserPromptPart("t1")]),
                                  [("protected", _protected("turn 1", [])), ("7:needs", NEEDS)], run="run1")])
    assert [key for key, _ in _frozen(before, _last_stated([]))] == ["7:needs"]


def test_the_date_line_is_stated_on_the_first_request_and_again_only_when_the_date_changes():
    """(item P), today's date is a layer-7 line stated once (also on a tool step) and again only when it changes."""
    first = stated(ModelRequest(parts=[UserPromptPart("Hi")]), [("today", "Today is 2026-11-23 (UTC).")])
    assert _due([("today", "Today is 2026-11-23 (UTC).")], _last_stated([first]), "run_1", held=frozenset({"today"})) == []
    assert _due([("today", "Today is 2026-11-24 (UTC).")], _last_stated([first]), "run_1", held=frozenset({"today"})) == [
        ("today", "Today is 2026-11-24 (UTC).")]


def test_a_restated_section_says_once_that_it_replaces_and_a_gone_one_is_closed_once():
    """A section stated again carries the fixed `REPLACES` line after its
    heading; a section no longer produced gets its closing line once; neither repeats while nothing changes."""
    from agentogami.kernel.context.tail import REPLACES
    first = stated(ModelRequest(parts=[UserPromptPart("Help")]), _sections(NEEDS, FILES))
    changed = "## Needs captured so far\n- [S1] Answer FAQs\n- [S2] Fast"
    [(key, text)] = _due(_sections(changed, FILES), _last_stated([first]), "run_1")
    assert key == "7:needs" and text == "## Needs captured so far\n" + REPLACES + "\n- [S1] Answer FAQs\n- [S2] Fast", text
    second = stated(ModelRequest(parts=[UserPromptPart("More")]), [(key, text)])
    assert _due(_sections(changed, FILES), _last_stated([first, second]), "run_1") == []
    [(gone, closing)] = _due(_sections(changed), _last_stated([first, second]), "run_1")
    assert gone == "7:files" and _is_closing(closing) and REPLACES not in closing
    third = stated(ModelRequest(parts=[UserPromptPart("Again")]), [(gone, closing)])
    assert _due(_sections(changed), _last_stated([first, second, third]), "run_1") == [], "closed once"


def test_the_request_that_makes_a_summary_never_states_a_section_twice_with_two_texts():
    """The request whose summary is made now reads the client again (for what only a summary's
    request states, the brain's Resume block after a reset), but a section `state_request` already read for that request keeps
    the text it read: the summary's head never states a newer text of it than the request's own end does."""
    import asyncio
    from types import SimpleNamespace
    from agentogami.kernel.context.tail import RequestTail
    reads = []

    async def volatile(identity, messages):
        reads.append(1)
        return [Section("client", f"## Client state\nread {len(reads)}", step=True)]

    tail = RequestTail(volatile=volatile)
    deps = _run_deps("run_1")
    older = stated(ModelRequest(parts=[UserPromptPart("Hi")]), [("7:client", "## Client state\nread 0")])
    history = [older]
    request = ModelRequest(parts=[UserPromptPart("Go on")])

    async def go():
        await tail.state_request(deps, history, request)
        note = ModelRequest(parts=[UserPromptPart("<untrusted_history_summary>\nS\n</untrusted_history_summary>")])
        return await tail._restated(deps, SimpleNamespace(messages=[*history, request]), [note, request], [note, request])

    restated = asyncio.run(go())
    assert stated_texts(request) == ["## Client state\n" + REPLACES + "\nread 1"]
    assert all("read 2" not in str(text) for _, text in restated), restated


def _run_deps(run_id):
    """A run's deps for the tail's own reads (no database: the tail without a status port)."""
    from datetime import timedelta
    from agentogami.contracts import Limits, Principal, PrincipalKind, RunDeps, RunIdentity, RunScope

    class _Stop:
        def is_set(self):
            return False

        def reason(self):
            return None

        def set(self, reason):
            raise AssertionError(reason)

    identity = RunIdentity(
        principal=Principal(client_id="c1", tenant_id="t1", subject_id="u1", kind=PrincipalKind.USER, scopes=frozenset()),
        acting_as=None, session_id="s-" + run_id, run_id=run_id, segment_id="g-" + run_id, root_run_id=run_id,
        parent_run_id=None, policy_revision=0, generation=1)
    scope = RunScope(allowed_tools=frozenset(), limits=Limits(model_requests=40, tool_calls=80, active_time_s=600.0,
                     policy_denials=3, spend=10_000_000), depth=0, deadline=datetime.now(timezone.utc) + timedelta(hours=1))
    return RunDeps(identity=identity, scope=scope, stop=_Stop())


def test_a_step_section_that_vanishes_during_a_tool_loop_is_closed_on_the_next_tool_step():
    """A step section stated earlier in the run (a running self-test's
    progress) and no longer produced is closed on the next request of the same tool loop, not deferred to the person's next
    turn; a section that is not a step section still waits for the next turn."""
    import asyncio
    from agentogami.kernel.context.tail import RequestTail
    reads = []

    async def volatile(identity, messages):
        reads.append(1)
        if len(reads) == 1:
            return [Section("design-phases", "## Design phases\nrunning", step=True),
                    Section("self-test-progress", "## Self-test progress\n3 of 4 case runs done", step=True),
                    Section("needs", "## Needs\nS1", step=False)]
        return [Section("design-phases", "## Design phases\nfinished; 4 of 4 passed", step=True)]

    tail = RequestTail(volatile=volatile)
    deps = _run_deps("run_loop")
    first = ModelRequest(parts=[UserPromptPart("Run the self-test")])
    step = ModelRequest(parts=[ToolReturnPart("read_agent_quality", "done", tool_call_id="c1")])

    async def go():
        await tail.state_request(deps, [], first)
        await tail.state_request(deps, [first], step)

    asyncio.run(go())
    texts = stated_texts(step)
    assert any("## Self-test progress\n(Nothing under this heading now" in text for text in texts), texts
    assert not any("## Needs" in text for text in texts), "a per-turn section still waits for the next turn"
