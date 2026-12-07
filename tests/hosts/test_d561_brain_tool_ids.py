"""The brain could not read an id a tool demanded.

In turn 4 the brain passed a guessed `workspace_id` ("ws_000000000000") to propose_agent_ops, which takes none (the host binds the
draft to the run's workspace) and refused it; in turn 7 it asked the client for "your workspace ID, which the platform shows on
your agent's page", to stage a test set (stage_quality_set requires workspace_id). A client is never asked for an internal id and
the model never guesses one.

1. The class: every required identifier argument of every tool the assembled brain holds has a row in `SOURCES`, which says
   where the brain gets the value: filled by the host from the run itself, shown by the host on every turn, returned by a named
   READ tool of the same toolset, made by the brain's own earlier call, or a name the brain chooses. A new tool with an id the
   brain cannot read fails here; so does a row whose source tool or host text is gone.
2. The instance: a made-up workspace id on propose_agent_ops is refused, the refusal is recorded in the run's own messages, no
   draft is written, and the same request already carried the run's OWN workspace id in the platform's facts.
"""
from __future__ import annotations

import importlib
import inspect
import json
import re

import httpx
import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from tests.clients.test_brain_client import brain_db  # noqa: F401
from tests.hosts.test_brain_census_classes import assembled_specs
from wiring_harness import settings_for

from agentogami.testing.census.models import CensusTransport, Text, ToolCall

pytestmark = pytest.mark.postgres

# What makes a required argument an identifier: its name, or an id-shaped pattern in its schema (64 or 32 hex, a workspace id).
ID_NAME = re.compile(r"(^|_)(id|ids|ref|hash|sha256|version|selection|index|task|session|credential|connector|parent|base|path)$")
NOT_ID_TYPES = {"integer", "number", "boolean", "array", "object"}

# Where each source of kind "host" is rendered: (module, a phrase of that rendering). The phrase is looked for in the module's text,
# so a renamed or dropped line fails here.
HOST_TEXT = {
    "project-facts": ("brain.project_record", "Workspace id, for tools that ask for workspace_id"),   # p12
    "status: improvement task": ("brain.phases", "Improvement task: "),
    "status: self-test evaluation": ("brain.phases", "Self-test evaluation "),
    "status: published set and test world": ("brain.phases", "version {version_id} (sha256 {sha256}) published"),
    "workbench": ("agentogami.hosts.workbench", "Workbench task: "),
    "spill notice": ("agentogami.kernel.dispatch.spill", "persisted-output"),
}

# (tool, argument) -> (kind, source). kind:
#   "filled"  the host fills it from the run when it is left out (the argument is optional, so it never reaches this table);
#   "host"    the host shows it to the brain on every turn, from the run's own records (HOST_TEXT), and the tool checks it;
#   "read"    a named READ tool of the same toolset returns it;
#   "made"    the brain's own earlier call to the named tool returned it (the draft, the build, the self-test it started);
#   "named"   the brain chooses the value itself, in the named tool (a draft's or a connection's name);
#   "gap"     no way to read it yet: listed in the report and in fixed in its own lane.
# The quality tools' workspace moved from "host" (the facts block's line, 's stop-gap) to "filled": optional, absent
# from the schema the model reads, and bound by the host to the run's own workspace when the call is prepared
# (capabilities/quality/workspace_arg.py; tests/hosts/test_d573_quality_workspace.py proves the fill and the attack).
# Brain.build_agent still offered workspace_id, and the brain passed it on
# every build; it is the run's bound workspace (`BrainBuildDestination.bound_workspace`, which refuses another by name), so the
# schema no longer offers it either.
FILLED = {(tool, "workspace_id") for tool in (
    "approve_quality_fixture", "approve_quality_set", "edit_candidate", "eval_run", "propose_cases", "publish_quality_change",
    "review_feedback", "run_agent_test", "stage_quality_fixture", "stage_quality_set", "transition_quality_case",
    "brain.build_agent")}
SOURCES = {
    **{(tool, "draft_id"): ("named", stage) for tool, stage in (
        ("approve_quality_fixture", "stage_quality_fixture"), ("approve_quality_set", "stage_quality_set"),
        ("propose_cases", "propose_cases"), ("publish_quality_change", "stage_quality_set"),
        ("stage_quality_fixture", "stage_quality_fixture"), ("stage_quality_set", "stage_quality_set"))},
    **{(tool, "task"): ("host", "status: improvement task") for tool in (
        "ask_critic", "edit_candidate", "improvement_step", "record_weekly_check")},
    # The ws_ file tools' task may be left out (this conversation's task), so they have no row; see OPTIONAL below
    **{(tool, "task"): ("host", "workbench") for tool in ("run_code", "run_in_sandbox", "test_scaffold")},
    **{(tool, "task"): ("read", "list_tasks") for tool in (
        "attach_task", "read_task", "revise_task", "set_auto_resume", "set_task_state", "todo_write")},
    # Eval_run's (and run_agent_test's, the same tool) five pins may be left out, and the admission names the
    # committed build, the current set and the current world (`QualityEvaluation.named_pins`), so they have no row; see OPTIONAL
    ("ask_critic", "evaluation_id"): ("host", "status: self-test evaluation"),
    ("improvement_step", "baseline_evaluation_id"): ("host", "status: self-test evaluation"),
    ("record_weekly_check", "evaluation_id"): ("made", "eval_run"),
    ("brain.build_agent", "spec_hash"): ("made", "propose_agent_ops"),
    ("edit_candidate", "base"): ("made", "brain.build_agent"),
    ("edit_candidate", "parent"): ("made", "edit_candidate"),
    ("fetch_passage", "passage_id"): ("read", "search_knowledge"),
    **{("ingest_document", arg): ("read", "get_page_selection") for arg in ("index", "selection", "artifact_id")},
    **{("ingest_pages", arg): ("read", "get_page_selection") for arg in ("index", "selection")},
    **{("remove_source", arg): ("read", "get_page_selection") for arg in ("index", "selection", "source_id")},
    ("record_connection_need", "ref"): ("named", "record_connection_need"),
    ("introspect_database", "ref"): ("named", "record_connection_need"),
    ("test_connection", "ref"): ("named", "record_connection_need"),
    ("propose_named_query", "credential"): ("named", "record_connection_need"),
    ("try_named_query", "credential"): ("named", "record_connection_need"),
    ("try_connector_read", "connector"): ("named", "propose_connector"),
    ("project_read", "path"): ("read", "project_list"),
    ("ws_read", "path"): ("read", "ws_list"),
    ("ws_edit", "path"): ("read", "ws_list"),
    # Ws_write takes (path, content) or `files`, so its path is not required alone; see OPTIONAL
    ("research_read", "ref"): ("read", "research_search"),
    ("read_artifact", "ref"): ("host", "spill notice"),
    ("search_artifact", "ref"): ("host", "spill notice"),
    # fix 2: the case's version id is the case id read_agent_quality lists (current_set); its sha256 and revision are filled
    # by the host from the case's current version (FILLED), and the card binds the current set it is in.
    ("transition_quality_case", "version_id"): ("read", "read_agent_quality"),
}
FILLED |= {("transition_quality_case", "sha256"), ("transition_quality_case", "expected_revision")}
# The tools the brain at p13 does not hold (todo_write, run_agent_test) have no rows there
from agentogami.testing.brain_census import P13_NOT_HELD  # noqa: E402
from brain.tool_text import PROMPT as _PROMPT  # noqa: E402
if _PROMPT == "p13":
    SOURCES = {key: value for key, value in SOURCES.items() if key[0] not in P13_NOT_HELD}
    FILLED = {key for key in FILLED if key[0] not in P13_NOT_HELD}
# Identifiers that were required and are now optional, each with what the tool does when it is left out (the decision says it):
# a change that makes one required again lands in `required - SOURCES` above and needs a row.
OPTIONAL = {
    **{(tool, "task"): "this conversation's task" for tool in ("ws_edit", "ws_glob", "ws_grep", "ws_list", "ws_read", "ws_write")},
    ("ws_write", "path"): "the single form's path, or `files`",
    **{(tool, arg): "the admission names the committed build, the current set and world" for tool in ("eval_run", "run_agent_test")
       for arg in ("set_version", "set_sha256", "fixture_version", "fixture_sha256", "agent_version")},
}
# The rows still open, by name, so a new gap fails the test instead of joining the list unseen (none since ).
KNOWN_GAPS = set()


def _identifiers(spec):
    schema = spec.input_model.model_json_schema()
    for name in schema.get("required", ()):
        prop = schema["properties"][name]
        if prop.get("type") in NOT_ID_TYPES:
            continue
        shape = json.dumps(prop)
        if ID_NAME.search(name) or "[a-f0-9]{" in shape or "^ws_" in shape:
            yield name


def test_every_identifier_a_brain_tool_requires_has_a_source_the_brain_can_read(brain_db, tmp_path):
    specs = assembled_specs(brain_db, tmp_path)
    required = {(name, arg) for name, spec in specs.items() for arg in _identifiers(spec)}
    assert sorted(required - set(SOURCES)) == [], "a required id with no source the brain can read: add the host fill or a read"
    assert sorted(set(SOURCES) - required) == [], "a row for an argument the brain's tools no longer require"
    for (tool, arg), (kind, source) in SOURCES.items():
        if kind == "host":
            module, phrase = HOST_TEXT[source]
            assert phrase in inspect.getsource(importlib.import_module(module)), (tool, arg, source)
        elif kind == "read":
            assert source in specs and specs[source].effect.value == "read", (tool, arg, source)
        elif kind in ("made", "named", "gap"):
            assert source in specs, (tool, arg, source)
        else:
            raise AssertionError((tool, arg, kind))
    assert {key for key, (kind, _) in SOURCES.items() if kind == "gap"} == KNOWN_GAPS
    # the instance (turn 4): the draft tool takes no workspace id. read_agent_quality keeps an optional one in its schema: at the
    # workspace home it names which of the client's agents (from list_my_agents); in a design conversation it is left out and
    # another id is refused by name (brain_home.OWN_ONLY, tests/hosts/test_brain_home_tools.py)
    assert "workspace_id" not in specs["propose_agent_ops"].input_model.model_fields
    assert not specs["read_agent_quality"].input_model.model_fields["workspace_id"].is_required()
    # the same class, filled by the host: attach_task's conversation is the run's own when it is left out
    assert not specs["attach_task"].input_model.model_fields["session"].is_required()
    # Each argument made optional is still a declared field the model may leave out
    for tool, arg in OPTIONAL:
        if tool in specs:   # run_agent_test is not held at p13
            field = specs[tool].input_model.model_fields.get(arg)
            assert field is not None and not field.is_required(), (tool, arg, OPTIONAL[(tool, arg)])
    # Each filled argument is a declared field the model may leave out, and its schema does not offer it
    for tool, arg in FILLED:
        model = specs[tool].input_model
        assert arg in model.model_fields and not model.model_fields[arg].is_required(), (tool, arg)
        assert arg not in model.model_json_schema()["properties"], (tool, arg)


def _run(brain_api_db, brain_client, tmp_path, script):
    """One p12 designer turn on the packaged brain (real kernel and Postgres, scripted model); returns the model's requests, the
    run's stored message payloads, the workspace id and the draft (None when none was written)."""
    from sqlalchemy import select
    from agentogami.hosts.api import create_app
    from agentogami.hosts.auth import authenticator_for
    from agentogami.hosts.bootstrap import bootstrap
    from agentogami.hosts.brain import host_brain_deps
    from agentogami.hosts.client import load_client
    from agentogami.hosts.product import ProductServices
    from agentogami.hosts.task_sandbox import configured_task_sandbox
    from agentogami.hosts.wiring import open_kernel
    from agentogami.kernel.state import tables
    from tests.hosts.test_brain_connection_services import on_the_host
    from tests.hosts.test_brain_designer_tools_native import with_designer_tool
    with_designer_tool(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, "dev")
    products = ProductServices(tmp_path / "d561-workspaces")
    actor = _who(settings.client_id)
    wid = products.create(actor)
    model = CensusTransport("anthropic", script)
    seen = {}

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                                   _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
                    started = await api.post(f"/api/sessions/brain:{wid}/runs", headers=_headers(),
                                             json={"input": "Help café staff answer customers.", "request_key": "d561"})
                    assert started.status_code == 202, started.text
                    run_id = started.json()["run_id"]
                    [lease] = await kernel.runtime._claim_for_worker("designer", 1)
                    await kernel.runtime.execute(lease)
                    async with kernel.host.engine.connect() as conn:
                        seen["messages"] = [row.payload for row in (await conn.execute(
                            select(tables.messages.c.payload).where(tables.messages.c.run_id == run_id)
                            .order_by(tables.messages.c.idx))).all()]
    on_the_host(brain_client, scenario())
    from brain import designer_ops as ops
    try:
        draft = products.owned(actor, wid).read_file(wid, ops.DRAFT_PATH)
    except Exception:   # noqa: BLE001 - no draft written
        draft = None
    return [json.loads(request.body) for request in model.requests], seen["messages"], wid, draft


def test_a_made_up_workspace_id_on_the_draft_tool_is_refused_recorded_and_the_run_already_showed_its_own(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    from clients.brain.host_states import as_p12
    from tests.hosts.test_brain_designer_tools_native import say
    as_p12(brain_client, monkeypatch)
    ops = [{"op": "set_purpose", "text": "You answer café customers from the menu.", "evidence": say()}]
    requests, messages, wid, draft = _run(brain_api_db, brain_client, tmp_path, [
        ToolCall("propose_agent_ops", {"workspace_id": "ws_000000000000", "ops": ops}), Text("It did not go through.")])
    assert wid != "ws_000000000000"
    # the request that carried the guess already showed the run's own id, from the host
    first = json.dumps(requests[0], ensure_ascii=False)
    assert f"Workspace id, for tools that ask for workspace_id: {wid}" in first
    assert "ws_000000000000" not in first
    # refused: the model read the reason in the next request, and nothing was written for either workspace
    retry = [part for message in messages for part in message.get("parts", ()) if part.get("part_kind") == "retry-prompt"]
    assert len(retry) == 1 and retry[0]["tool_name"] == "propose_agent_ops", messages
    assert "workspace_id" in retry[0]["content"] and "Extra inputs are not permitted" in retry[0]["content"]
    assert draft is None
    # recorded: the refusal is in the run's own stored messages (the platform's record; the admin transcript withholds payloads)
    assert "workspace_id" in json.dumps(requests[-1]["messages"][-1], ensure_ascii=False)
