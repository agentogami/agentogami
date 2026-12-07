"""BF.3 slice (brain-first-studio §3.3, BF.3, BF.7): `offer_actions`, the Home hand-off to building.

The brain at Home builds nothing; when a client wants a new agent it offers one `start_build` card whose brief Studio opens at
`/new` (BF.6). This slice accepts only that kind (1 to 3 cards); `open` and `reply` are refused like any unknown kind until BF.3's
full union lands. The tool is READ, offered in the person's Home conversation only, and its cards reach the Home transcript as
an `actions` part that is validated again at read time. Owner bug 2026-11-04: the brain said "open New agent from your Home page"
in text and nothing in Studio could take the person there.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy import select, update
from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart, UserPromptPart

from agentogami.hosts.workspace_transcripts import _wire_transcript
from agentogami.kernel.state import tables
from agentogami.testing.db import run_async
from brain import home_tools
from brain.ext.workspace import WorkspaceError
from brain.home_tools import ACTION_BRIEF_MAX, ACTION_LABEL_MAX, MAX_ACTION_CARDS, OfferActionsArgs


def card(**changes):
    return {"kind": "start_build", "label": "Build this agent", "brief": "An agent that answers from my documents.", **changes}


def accepted(cards):
    return OfferActionsArgs.model_validate_json(json.dumps({"cards": cards}))


def test_the_parameters_are_the_appendix_b_values():
    assert (MAX_ACTION_CARDS, ACTION_LABEL_MAX, ACTION_BRIEF_MAX) == (3, 60, 2000)


@pytest.mark.parametrize("bad", [
    card(kind="go_live"), card(kind="create_agent"), card(kind="open", page="inbox"),
    {"kind": "open", "page": "home", "label": "Home"}, {"kind": "reply", "label": "Yes, build it"},
    card(extra="x"), card(label="x" * (ACTION_LABEL_MAX + 1)), card(brief="x" * (ACTION_BRIEF_MAX + 1)),
    card(label=""), card(brief=""), card(label="   "), {"label": "no kind", "brief": "b"},
    card(kind="start_build ")])
def test_t_bf3b_a_card_that_is_not_a_plain_start_build_is_refused_by_input_validation(bad):
    with pytest.raises(ValidationError):
        accepted([bad])


@pytest.mark.parametrize("label", ["Build \u202Etxet", "\u202Eevil", "Two\nlines", "tab\there", "nul\x00", "\u200bzero width", "\u2066isolate",
                                   "\u200ehidden mark", "\u061carabic mark"])
def test_t_bf3c_a_label_with_a_control_or_format_character_is_refused(label):
    """Attack: a bidi override (U+202E) reorders what the button reads; a newline breaks the one-line button (categories Cc, Cf)."""
    with pytest.raises(ValidationError):
        accepted([card(label=label)])


def test_t_bf3c_persian_labels_keep_their_zero_width_non_joiner_and_a_brief_keeps_its_newlines():
    persian = "ساخت دستیار می\u200cخواهم"
    assert accepted([card(label=persian, brief="خط یک\nخط دو")]).cards[0].label == persian
    assert accepted([card(brief="line one\nline two \u202e")]).cards[0].brief.startswith("line one\n")


def test_t_bf3b_an_unknown_field_on_the_call_and_a_card_of_the_wrong_type_are_refused():
    for body in ({"cards": [card()], "workspace_id": "ws_000000000000"}, {"cards": card()}, {"cards": "start_build"}, {}):
        with pytest.raises(ValidationError):
            OfferActionsArgs.model_validate_json(json.dumps(body))


def test_t_bf3e_no_card_and_four_cards_are_refused_one_and_three_pass():
    for count in (0, MAX_ACTION_CARDS + 1):
        with pytest.raises(ValidationError):
            accepted([card(label=f"Build {n}") for n in range(count)])
    for count in (1, MAX_ACTION_CARDS):
        assert len(accepted([card(label=f"Build {n}") for n in range(count)]).cards) == count
    assert accepted([card(label="x" * ACTION_LABEL_MAX, brief="b" * ACTION_BRIEF_MAX)]).cards[0].label == "x" * ACTION_LABEL_MAX


def test_t_bf3c_a_label_that_looks_like_a_link_or_markup_comes_back_as_plain_text():
    labels = ["javascript:alert(1)", "<img src=x onerror=alert(1)>", "https://evil.example/login", "[click](javascript:void(0))"]
    cards = [card(label=label, brief=f"brief {n}") for n, label in enumerate(labels[:3])]
    shown = accepted(cards)
    assert [c.label for c in shown.cards] == labels[:3], "nothing is rewritten, escaped or turned into a link host-side"
    assert accepted([card(label=labels[3])]).cards[0].label == labels[3]


def _call(args):
    return SimpleNamespace(prepared=SimpleNamespace(args=args))


def test_the_tool_body_needs_the_authenticated_host_binding():
    """Attack: a run whose deps are not the host's Home binding (no person) gets no cards."""
    async def call():
        return await home_tools.offer_actions.fn(_call({"cards": [card()]}), SimpleNamespace(deps=object()))
    with pytest.raises(WorkspaceError, match="authenticated host binding"):
        run_async(call())


def _outcome(deps):
    return run_async(home_tools.offer_actions.fn(_call({"cards": [card()]}), SimpleNamespace(deps=deps)))


def test_the_tool_body_shows_cards_for_the_home_binding_and_refuses_a_design_conversations_binding():
    """Attack: a run bound to a design conversation's agent (`workspace_id` set), directly or as `_BoundBrain.home`, that calls the
    tool gets the fixed no-effect refusal, the same reason as the home reads', and no card."""
    from agentogami.hosts.brain_home import HOME_ONLY
    from brain.bound_services import _BoundBrain, _BoundHome
    assert home_tools.HOME_ONLY == HOME_ONLY, "one fixed reason for every home-only read"
    unused = SimpleNamespace   # the three reads are never called by this tool
    at_home = _BoundHome(agents=unused, inbox=unused, quality=unused, workspace_id=None)
    assert json.loads(_outcome(at_home).model_result) == {"cards": [card()], "untrusted": True}
    design = _BoundHome(agents=unused, inbox=unused, quality=unused, workspace_id="ws_000000000000")
    inside_brain = object.__new__(_BoundBrain)
    object.__setattr__(inside_brain, "home", design)   # the design conversation's binding is `_BoundBrain.home`
    for deps in (design, inside_brain):
        refused = _outcome(deps)
        assert json.loads(refused.model_result) == {"ok": False, "error": HOME_ONLY}
        assert "cards" not in refused.model_result


def test_the_tool_is_a_guarded_read_that_is_never_asked():
    spec = home_tools.offer_actions.spec
    assert (spec.name, spec.effect.value, spec.untrusted) == ("offer_actions", "read", True)
    assert spec.approval == home_tools.NEVER and not spec.scopes - {"tools.read"}
    assert spec.input_model is OfferActionsArgs
    assert "offer_actions" in home_tools.HOME_TOOLS


# --- the Home transcript's `actions` part (BF.3 wire) -------------------------------------------------------------------

def _call_part(name, args, call_id):
    return ModelResponse(parts=[ToolCallPart(tool_name=name, args=args, tool_call_id=call_id)])


def _back(name, content, call_id):
    return ModelRequest(parts=[ToolReturnPart(tool_name=name, content=content, tool_call_id=call_id)])


def _rows(returned, *, name="offer_actions", args=None):
    return [("run_a", 0, ModelRequest(parts=[UserPromptPart(content="I want an agent for my documents")])),
            ("run_a", 1, _call_part(name, args if args is not None else {"cards": [card()]}, "c1")),
            ("run_a", 2, _back(name, returned, "c1")),
            ("run_a", 3, ModelResponse(parts=[TextPart(content="It is built on its own page.")]))]


def _actions(transcript):
    return [part for message in transcript for part in message["parts"] if part["kind"] == "actions"]


def _result(cards):
    return json.dumps({"cards": cards, "untrusted": True}, ensure_ascii=False)


def test_the_actions_part_follows_the_completed_return():
    transcript = _wire_transcript(_rows(_result([card()])))
    [part] = _actions(transcript)
    assert part["cards"] == [card()] and part["id"]
    # it sits right after its tool part, in the brain's own message
    parts = [p["kind"] for m in transcript for p in m["parts"] if m["role"] == "assistant"]
    assert parts.index("actions") == parts.index("tool") + 1


def test_no_actions_part_before_the_call_returned_or_after_a_refusal():
    from pydantic_ai.messages import RetryPromptPart
    pending = _rows(_result([card()]))[:2]
    assert _actions(_wire_transcript(pending)) == []
    refused = _rows(_result([card()]))
    refused[2] = ("run_a", 2, ModelRequest(parts=[RetryPromptPart(content="refused", tool_name="offer_actions",
                                                                  tool_call_id="c1")]))
    assert _actions(_wire_transcript(refused)) == []


def test_a_stored_card_made_invalid_is_dropped_at_read_time_and_an_emptied_part_is_not_shown():
    mixed = [card(label="Good"), card(kind="go_live"), card(label="x" * 61), {"kind": "reply", "label": "hi"},
             card(extra="x"), "not a card", card(label="Also good", brief="another")]
    [part] = _actions(_wire_transcript(_rows(_result(mixed))))
    assert [c["label"] for c in part["cards"]] == ["Good", "Also good"]
    for invalid in ([card(kind="open")], [], "nope", None):
        assert _actions(_wire_transcript(_rows(_result(invalid)))) == []
    for garbage in ("not json", "[]", json.dumps({"cards": "x"}), json.dumps({"ok": False, "error": "refused"})):
        assert _actions(_wire_transcript(_rows(garbage))) == []


def test_more_than_three_stored_cards_show_only_the_first_three():
    many = [card(label=f"Build {n}") for n in range(5)]
    [part] = _actions(_wire_transcript(_rows(_result(many))))
    assert [c["label"] for c in part["cards"]] == ["Build 0", "Build 1", "Build 2"]


def test_only_the_offer_actions_tool_makes_an_actions_part():
    """Attack: another tool whose result looks like cards (a research passage, an agent's name) never becomes a card."""
    assert _actions(_wire_transcript(_rows(_result([card()]), name="research_read", args={"id": "x"}))) == []


def test_a_card_carries_only_its_own_fields_to_the_wire():
    stored = card()
    stored_json = json.dumps({"cards": [{**stored, "href": "javascript:alert(1)"}]})
    assert _actions(_wire_transcript(_rows(stored_json))) == [], "an extra field makes the stored card invalid, so it is dropped"


# --- through the real kernel, dispatch and the Home route (Postgres, scripted model, no live call) -------------------------

def _tool_names(request):
    return [tool["name"] for tool in json.loads(request.body).get("tools", [])]


from clients.brain.test_asgi_brain import _headers, brain_api_db, brain_client  # noqa: E402,F401
from test_api import no_network  # noqa: E402,F401
from test_brain_home_tools import home_run, results  # noqa: E402
from test_home_conversation import count, drive, home_api, person  # noqa: E402
from agentogami.testing.census.models import Text, ToolCall  # noqa: E402


@pytest.mark.postgres
def test_t_bf3_home_offers_the_card_through_dispatch_and_the_transcript_shows_it(brain_api_db, brain_client, tmp_path):
    """The owner's bug (2026-11-04): a build request at Home ends in one reply and a card; no workspace, run or approval is
    created by offering it, and only the person's own Home transcript carries the part."""
    brief = "An agent that answers from my Word and PDF documents, in Persian and English; it says when the answer is missing."
    script = [ToolCall("offer_actions", {"cards": [card(label="Build my documents agent", brief=brief)]}),
              Text("It is built on its own page, where you add your documents.")]

    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, script) as (api, kernel, products, model, s):
            alice = person(s.client_id)
            before = {name: await count(kernel, name) for name in ("workspace_lifecycle", "approvals", "operations")}
            await home_run(api, kernel, text="I have documents and want an agent to answer them")
            assert "offer_actions" in _tool_names(model.requests[0])
            [(_, text, error)] = results(model, "offer_actions")
            assert not error and json.loads(text) == {"cards": [card(label="Build my documents agent", brief=brief)],
                                                       "untrusted": True}
            saved = (await api.get("/api/home/transcript", headers=_headers())).json()
            [part] = _actions(saved["messages"])
            assert part["cards"] == [card(label="Build my documents agent", brief=brief)]
            order = [p["kind"] for m in saved["messages"] if m["role"] == "assistant" for p in m["parts"]]
            assert order == ["tool", "actions", "text"], order
            assert products.list(alice) == [], "offering a card creates nothing"
            assert {name: await count(kernel, name) for name in before} == before
            # another person's Home transcript never shows it (existing isolation stays)
            other = (await api.get("/api/home/transcript", headers=_headers("bob"))).json()
            assert other["session_id"] is None and other["messages"] == []
    run_async(scenario())


@pytest.mark.postgres
def test_t_bf3b_a_refused_call_through_dispatch_shows_no_card(brain_api_db, brain_client, tmp_path):
    bad = [{"cards": [card(kind="go_live")]}, {"cards": [card(label="x" * 61)]}, {"cards": []}, {"cards": [{"kind": "reply", "label": "ok"}]}]
    expected = ["literal_error", "string_too_long", "too_short", "literal_error"]   # pydantic's own error type for each call
    script = [step for args in bad for step in (ToolCall("offer_actions", args), Text("Nothing to offer."))]

    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, script) as (api, kernel, products, model, s):
            for n, args in enumerate(bad):   # one refused call a run: the SDK ends a run after a second failed retry
                await home_run(api, kernel, key=f"bad-{n}")
                [*_, (_, text, error)] = results(model, "offer_actions")   # the history holds the earlier runs' results
                refusal = json.loads(text.split("\n\nFix the errors", 1)[0])   # pydantic's structured input-validation errors
                assert error is True and refusal and all(item["loc"][0] == "cards" for item in refusal), (args, text)
                assert refusal[0]["type"] == expected[n], (args, refusal)
            saved = (await api.get("/api/home/transcript", headers=_headers())).json()
            assert _actions(saved["messages"]) == []
            assert products.list(person(s.client_id)) == []
            assert await count(kernel, "operations") == 0, "a refused call admits no operation"
    run_async(scenario())


@pytest.mark.postgres
def test_t_bf3_a_design_conversation_is_not_offered_the_tool_and_cannot_call_it(brain_api_db, brain_client, tmp_path):
    """The Home hand-off is the Home conversation's alone (this slice): a design conversation's scope and its request carry no
    `offer_actions`, and a call made anyway is refused by dispatch, with no card in its transcript."""
    from brain import tool_text
    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, []) as (api, kernel, products, model, s):
            alice = person(s.client_id)
            wid = products.create(alice)
            for mode in ("work", "chat"):
                selected = await api.put(f"/api/workspaces/{wid}/sessions/brain:{wid}/mode", headers=_headers(),
                                         json={"selected_mode": mode})
                assert selected.status_code == 200, selected.text
                model._replies.append(Text("Ok."))
                started = await api.post(f"/api/sessions/brain:{wid}/runs", headers=_headers(),
                                         json={"input": f"design it ({mode})", "request_key": f"d-{mode}"})
                assert started.status_code == 202, started.text
                await drive(kernel)
                assert "offer_actions" not in _tool_names(model.requests[-1]), mode
                # only the hand-off is held back (and, at p13, Home's own reads of the other agents); read_agent_quality stays
                assert "read_agent_quality" in _tool_names(model.requests[-1]), "only Home's own tools are held back"
                assert ("list_my_agents" in _tool_names(model.requests[-1])) is (tool_text.PROMPT != "p13"), mode
                async with kernel.host.engine.connect() as conn:
                    scope = (await conn.execute(select(tables.runs.c.scope).where(
                        tables.runs.c.run_id == started.json()["run_id"]))).scalar_one()
                assert "offer_actions" not in scope["allowed_tools"], mode
                model._replies.extend([ToolCall("offer_actions", {"cards": [card()]}), Text("Done.")])
                started = await api.post(f"/api/sessions/brain:{wid}/runs", headers=_headers(),
                                         json={"input": f"call it anyway ({mode})", "request_key": f"c-{mode}"})
                await drive(kernel)
                [*_, (name, text, error)] = results(model, "offer_actions")
                assert name == "offer_actions" and json.loads(text) == {"error": "This tool is not available in this run."}, (mode, text)
                called = started.json()["run_id"]
                async with kernel.host.engine.connect() as conn:
                    denied = (await conn.execute(select(tables.outbox_events.c.payload).where(
                        tables.outbox_events.c.run_id == called, tables.outbox_events.c.type == "tool.denied"))).scalars().all()
                assert [event["tool"] for event in denied] == ["offer_actions"], (mode, denied)   # the refusal is recorded
            saved = (await api.get(f"/api/workspaces/{wid}/brain/transcript", headers=_headers())).json()
            assert _actions(saved["messages"]) == []
            # A continue-fresh run from a design conversation is a workspace run too, so it keeps the tool out
            model._replies.extend([ToolCall("offer_actions", {"cards": [card()]}), Text("Done.")])
            async with kernel.host.engine.begin() as conn:   # the source is a conversation that is full: its next turn can only be fresh
                await conn.execute(update(tables.runs).where(tables.runs.c.run_id == called).values(
                    status="limit_reached", limit_reason="context"))
            fresh = await api.post(f"/api/runs/{called}/continue-fresh", headers=_headers(),
                                   json={"input": "go on", "request_key": "fresh-d"})
            assert fresh.status_code == 202, fresh.text
            await drive(kernel)
            assert "offer_actions" not in _tool_names(model.requests[-1]) and "read_agent_quality" in _tool_names(model.requests[-1])
            [*_, (_, text, _)] = results(model, "offer_actions")
            assert json.loads(text) == {"error": "This tool is not available in this run."}
            async with kernel.host.engine.connect() as conn:
                scope = (await conn.execute(select(tables.runs.c.scope).where(
                    tables.runs.c.run_id == fresh.json()["run_id"]))).scalar_one()
            assert "offer_actions" not in scope["allowed_tools"]
    run_async(scenario())


@pytest.mark.postgres
def test_slice7_a_model_at_home_cannot_make_an_agent_only_the_cards_click_does(brain_api_db, brain_client, tmp_path):
    """Attack (Studio redesign slice 7): the start_build card's click is the only creator of an agent. Since Studio's card click
    now makes the agent and sends the brief in one press, a mis-routed question must never become an agent without it: a Home run whose
    model reaches for the tools that build or load an agent (the build approval, loading a draft, a made-up create tool) is refused, as a
    tool the run does not have; the card it may offer creates nothing. The person's agents, the workspace
    lifecycle, approvals and operations stay as they were."""
    # (the name on the wire, its arguments): valid arguments, so only the run's toolset can refuse the call
    reaches = [("brain_build_agent", {"spec_hash": "sha256:" + "0" * 64}), ("load_agent", {}),
               ("create_workspace", {"name": "Lead replier"})]
    script = [step for name, args in reaches for step in (ToolCall(name, args), Text("I could not do that here."))]
    script += [ToolCall("offer_actions", {"cards": [card()]}), Text("Press the card to start.")]

    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, script) as (api, kernel, products, model, s):
            alice = person(s.client_id)
            before = {name: await count(kernel, name) for name in ("workspace_lifecycle", "approvals", "operations")}
            for n, (name, _) in enumerate(reaches):
                await home_run(api, kernel, key=f"reach-{n}", text="Yes, build it now")
                assert name not in _tool_names(model.requests[0]), f"{name} is never offered at Home"
                [*_, (called, text, error)] = results(model, name)
                # not in the run's toolset at all: the SDK answers before any tool body or dispatch could run, and the answer is
                # saved in the run's history (the record of the refusal)
                assert called == name and error and text.startswith(f"Unknown tool name: '{name}'"), (name, text)
                assert "brain_build_agent" not in text.split("Available tools:", 1)[1]
                assert products.list(alice) == [], name
            await home_run(api, kernel, key="card", text="I want an agent for my documents")
            assert products.list(alice) == [], "offering the card creates nothing; only the person's click on it does"
            assert {name: await count(kernel, name) for name in before} == before
    run_async(scenario())
