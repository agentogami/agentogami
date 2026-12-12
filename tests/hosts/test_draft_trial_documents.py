"""(Issue #149, "The brain at p12"): `try_draft` tries a draft that reads documents, against the workspace's own documents.

Before every draft with the retrieval capability was refused ("a trial cannot read documents yet"): the trial's world was the
platform's made-up sample world with no knowledge pinned (`TestWorldHost.prepare_demo` refused any `knowledge_refs`), so the draft's
search had nothing to read. Now the trial's world also pins the documents the draft may read in THIS workspace, minted by the host
from trusted state exactly as the self-test's world is (`knowledge_scope.agent_knowledge_refs`), and copied into the world's own
schema (`test_world_knowledge.copy_knowledge`, which refuses a pin of another workspace). Everything else a trial is stays: one held
root run, the same spend, step and time limits, no machine truth.

Through the packaged brain at p12, the real kernel, dispatch, gateway (the embedding is a governed request on the trial's own run)
and real Postgres; the model and the embedding provider are one offline transport. No live call.

* The draft searches its document and answers; the brain gets the answer and the platform's own citations (`citation.emitted` of
  the trial run, never the draft's claim), and nothing of the agent's quality evidence or knowledge changes.
* The trial leaves exactly one record, its receipt (project/trials.json, engine-owned), named by the trial spec's hash; a
  refusal after the draft was read leaves a failed receipt with its reason code; nothing else of the workspace changes.
* Attacks, each refused or kept out and recorded: another workspace's document the draft names is never read; a draft whose
  documents are not read in yet is refused by name before anything starts; a person who is not client staff is refused before any
  document is pinned or embedded.
"""
from __future__ import annotations

import hashlib
import json
from contextlib import asynccontextmanager

import httpx
import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets  # noqa: F401
from test_api import no_network  # noqa: F401
from test_draft_trial_journey import _denied, _offer_at_p12, _parsed, _results, _say, _staff, _trial_runs
from test_home_conversation import person
from sqlalchemy import func, select
from wiring_harness import settings_for

from agentogami.kernel.state import tables
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres

INDEX = "client-knowledge-m3"   # brain.kernel.BRAIN_KNOWLEDGE_INDEX: the index the brain reads new documents into
MODEL = "baai/bge-m3"
SIZE = 1024
MENU = "Bread costs two coins and opens at eight on Friday."
OTHER = "Staff wages: bakers earn ten coins an hour."
QUESTION = "How much is the bread?"


class _Wire(httpx.AsyncBaseTransport):
    """One offline wire: an embedding request answers a constant vector (counted), every other request is the scripted model."""

    def __init__(self, model):
        self.model, self.embeddings = model, []

    @property
    def requests(self):
        return self.model.requests

    async def handle_async_request(self, request):
        if not request.url.path.endswith("/embeddings"):
            return await self.model.handle_async_request(request)
        payload = json.loads(request.content)
        self.embeddings.append(payload["input"])
        return httpx.Response(200, json={"object": "list", "model": payload["model"], "data": [
            {"object": "embedding", "index": n, "embedding": [1.0] + [0.0] * (SIZE - 1)} for n in range(len(payload["input"]))],
            "usage": {"prompt_tokens": 7, "total_tokens": 7}})


@asynccontextmanager
async def _api(db, root, tmp_path, script):
    """`test_home_conversation.home_api` with the embedding provider on the same offline wire."""
    from agentogami.hosts.api import create_app
    from agentogami.hosts.auth import authenticator_for
    from agentogami.hosts.bootstrap import bootstrap
    from agentogami.hosts.brain import host_brain_deps
    from agentogami.hosts.client import load_client
    from agentogami.hosts.product import ProductServices
    from agentogami.hosts.task_sandbox import configured_task_sandbox
    from agentogami.hosts.wiring import open_kernel
    settings = settings_for(db, tmp_path, root)
    client = load_client(root, "dev")
    products = ProductServices(tmp_path / "trial-document-workspaces")
    wire = _Wire(CensusTransport("anthropic", script))
    deps = await host_brain_deps(settings, client, _secrets(), products=products)
    async with httpx.AsyncClient(transport=wire) as http, bootstrap(settings, secrets=_secrets()) as host:
        async with open_kernel(host, client, http_client=http, client_deps=deps,
                               _task_sandbox=configured_task_sandbox()) as kernel:
            app = create_app(kernel, await authenticator_for(kernel), products=products)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
                yield api, kernel, products, wire, settings


async def _document(kernel, wid, source_id, name, text):
    """A ready document of workspace `wid`, as an ingest leaves it (one chunk, embedded with the index's model)."""
    from agentogami.capabilities.knowledge.store import KnowledgeChunk, KnowledgeStore
    from agentogami.contracts import TenantScope
    from agentogami.kernel.gateway.embeddings import EmbeddingVector
    store = KnowledgeStore(kernel.host.engine)
    scope = TenantScope(client_id=kernel.host.settings.client_id, tenant_id="t1")
    await store.create_index(INDEX, scope=scope, model_id=MODEL, dimensions=SIZE)
    await store.replace_source(INDEX, source_id, scope=scope, kind="document", source=name,
                               content_sha256=hashlib.sha256(text.encode()).hexdigest(), workspace_id=wid,
                               chunks=[KnowledgeChunk(source_id + "-1", text, EmbeddingVector(MODEL, SIZE, (1.0,) + (0.0,) * (SIZE - 1)))])


def _knowledge_draft(products, wid, sources):
    """The typed draft add_knowledge leaves: search over the index, the listed sources only, and the index's embedding role."""
    from brain.designer_ops import DraftState, dumps
    spec = {"spec_version": 1, "name": "bakery", "version": "1", "profile": "assist",
            "models": {"main": {"model": "anthropic:claude-opus-4-6", "max_output_tokens": 8192},
                       "embedding": {"model": "openrouter:" + MODEL, "max_output_tokens": 1}},
            "instructions": "You answer bakery customers from the menu. Search it before you answer.",
            "capabilities": {"retrieval": {"index": INDEX, "sources": sorted(sources)}}}
    draft = DraftState(spec=spec, spec_hash="cd" * 32, purpose_at="needs:1", knowledge_names={s: s + ".md" for s in sources})
    products.store().write_file(wid, "design/agent-draft.json", dumps(draft), authority="brain")


async def _quality_rows(kernel, wid):
    """Every quality record of the workspace but its root and its (closed) worlds: the agent's quality evidence."""
    from agentogami.capabilities.quality import tables as quality
    found = {}
    async with kernel.host.engine.connect() as conn:
        for table in (quality.drafts, quality.versions, quality.source_captures, quality.candidates, quality.evaluation_jobs,
                      quality.evaluation_attempts, quality.evaluation_attempt_states, quality.evaluation_reports,
                      quality.build_tasks, quality.feedback):
            if "workspace_id" in table.c:
                found[table.name] = (await conn.execute(select(func.count()).select_from(table).where(
                    table.c.workspace_id == wid))).scalar_one()
    return found


async def _knowledge_rows(kernel):
    from agentogami.capabilities.knowledge.store import chunk_rows, sources
    async with kernel.host.engine.connect() as conn:
        return ((await conn.execute(select(func.count()).select_from(sources))).scalar_one(),
                (await conn.execute(select(func.count()).select_from(chunk_rows))).scalar_one())


def test_a_staff_trial_of_a_knowledge_draft_searches_its_own_document_and_returns_the_platforms_citations(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    _staff(brain_client, "alice")
    _offer_at_p12(brain_client, monkeypatch)
    seen = {}

    async def answers_from_the_menu(sent):
        seen["search_result"] = json.dumps(json.loads(sent.body)["messages"][-1])
        return Text("Bread costs two coins.")
    script = [ToolCall("try_draft", {"question": QUESTION}), ToolCall("search_knowledge", {"query": "bread price", "top_k": 3}),
              answers_from_the_menu, Text("The draft found the price in the menu.")]

    async def scenario():
        async with _api(brain_api_db, brain_client, tmp_path, script) as (api, kernel, products, wire, s):
            alice = person(s.client_id)
            wid = products.create(alice)
            await _document(kernel, wid, "menu", "menu.md", MENU)
            _knowledge_draft(products, wid, ["menu"])
            status_before = products.store().status(wid)
            quality_before, knowledge_before = await _quality_rows(kernel, wid), await _knowledge_rows(kernel)
            await _say(api, kernel, wid, "Try the draft on the bread price.", "d-1")
            seen["result"] = _parsed(_results(wire.model)[0])
            seen["trials"] = await _trial_runs(kernel, wid)
            seen["embeddings"] = list(wire.embeddings)
            seen["status"] = (status_before, products.store().status(wid))
            seen["quality"] = (quality_before, await _quality_rows(kernel, wid))
            seen["knowledge"] = (knowledge_before, await _knowledge_rows(kernel))
            from agentogami.capabilities.quality.tables import worlds
            async with kernel.host.engine.connect() as conn:
                seen["worlds"] = (await conn.execute(select(worlds.c.phase).where(worlds.c.workspace_id == wid))).scalars().all()
                seen["limit"] = (await conn.execute(select(tables.budget_scopes.c.allowance).where(
                    tables.budget_scopes.c.kind == "root_run",
                    tables.budget_scopes.c.key.in_([t["run_id"] for t in seen["trials"]])))).scalar_one_or_none()
            from brain.ext.workspace import WorkspaceFileMissing
            try:
                seen["project"] = products.store().read_file(wid, "project/tried.md")
            except WorkspaceFileMissing:
                seen["project"] = None
            from agentogami.hosts.trial_receipts import read_receipts
            seen["receipts"] = read_receipts(products.owned(alice, wid), wid)
    run_async(scenario())

    result = seen["result"]
    assert result["ok"] is True, result
    [trial] = seen["trials"]
    assert result["trial"] == "trial " + trial["run_id"], result
    assert result["answer"] == "Bread costs two coins."
    # the draft searched its own document in the trial's world: the passage it was given is the menu's text
    assert "two coins" in seen["search_result"] and "menu.md" in seen["search_result"], seen["search_result"]
    # the citations are the platform's record of what the draft's search returned (`citation.emitted`), not the draft's claim
    assert result["citations"] == [{"title": "menu.md", "url": None}], result
    # the query was embedded as a governed request of the trial run (the gateway's embedding route), once
    assert seen["embeddings"] == [["bread price"]], seen["embeddings"]
    # one trial, the same limits as before: the person's own root run, one answer's spend (the answer-only limit, USD 0.80)
    assert trial["session_id"].startswith(f"trial:") and trial["status"] == "completed" and trial["parent_run_id"] is None
    assert int(seen["limit"]) <= 800_000, seen["limit"]
    assert result["trials_left_this_turn"] == 2 and "UNBUILT draft" in result["note"] and "not a self-test" in result["note"]
    # its world (and the copy of the document in it) was closed
    assert seen["worlds"] and set(seen["worlds"]) == {"dropped"}, seen["worlds"]
    # never machine truth: no phase moved, no quality evidence of the agent, the client's knowledge unchanged, no tried line
    assert seen["status"][0] == seen["status"][1]
    assert seen["quality"][0] == seen["quality"][1] and not any(seen["quality"][1].values()), seen["quality"]
    assert seen["knowledge"][0] == seen["knowledge"][1], "a trial reads documents and never writes one"
    assert seen["project"] is None
    # the one record a trial leaves (wired at integration): a receipt that the try ran, in the engine-owned
    # project/trials.json, naming the trial spec by its hash; a record of the try, never of the agent's quality (checked above)
    [receipt], folded = seen["receipts"]
    assert folded == 0 and result["receipt"]["id"] == receipt["id"], (result, receipt)
    assert receipt["kind"] == "draft_trial" and receipt["outcome"] == "passed" and receipt["reason"] is None, receipt
    assert receipt["content_hash"] == "sha256:" + trial["spec_hash"], receipt
    assert receipt["facts"] == {"answered": True, "citations": 1, "status": "completed", "cost": result["cost"]}, receipt
    assert "two coins" not in json.dumps(receipt) and QUESTION not in json.dumps(receipt), "no answer or question text in it"


def test_a_trial_never_reads_another_workspaces_document_and_a_draft_with_none_read_in_is_refused_by_name(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """Attack: the draft of workspace A names a document of workspace B (same person, same tenant, same index). The trial's world
    pins only A's documents, so B's text never reaches the draft. A draft whose documents are all elsewhere, or not read in yet,
    is refused before anything starts, naming the one step that makes it work; the refusal is the call's recorded no-effect
    result."""
    _staff(brain_client, "alice")
    _offer_at_p12(brain_client, monkeypatch)
    seen = {}

    async def answers(sent):
        seen["search_result"] = json.dumps(json.loads(sent.body)["messages"][-1])
        return Text("Bread costs two coins.")
    script = [ToolCall("try_draft", {"question": QUESTION}), ToolCall("search_knowledge", {"query": "wages", "top_k": 5}), answers,
              Text("Done."),
              ToolCall("try_draft", {"question": "And the wages?"}), Text("Refused: nothing to read.")]

    async def scenario():
        async with _api(brain_api_db, brain_client, tmp_path, script) as (api, kernel, products, wire, s):
            alice = person(s.client_id)
            mine, other = products.create(alice), products.create(alice)
            await _document(kernel, mine, "menu", "menu.md", MENU)
            await _document(kernel, other, "wages", "wages.md", OTHER)
            _knowledge_draft(products, mine, ["menu", "wages"])
            first = await _say(api, kernel, mine, "Try it.", "x-1")
            seen["mixed"] = _parsed(_results(wire.model)[-1])
            _knowledge_draft(products, mine, ["wages"])
            embedded = len(wire.embeddings)
            second = await _say(api, kernel, mine, "Try it again.", "x-2")
            seen["foreign"] = _parsed(_results(wire.model)[-1])
            seen["embedded_after_refusal"] = len(wire.embeddings) - embedded
            seen["trials"] = await _trial_runs(kernel, mine, other)
            ops = tables.operations
            async with kernel.host.engine.connect() as conn:
                seen["ops"] = (await conn.execute(select(ops.c.status).where(ops.c.run_id == second,
                                                                             ops.c.tool == "try_draft"))).scalars().all()
            seen["first"] = first
            from agentogami.hosts.trial_receipts import read_receipts
            seen["receipts"] = read_receipts(products.owned(alice, mine), mine)[0]
            seen["other_receipts"] = read_receipts(products.owned(alice, other), other)[0]
    run_async(scenario())

    assert seen["mixed"]["ok"] is True, seen["mixed"]
    assert "wages" not in seen["search_result"].lower() and "ten coins" not in seen["search_result"], seen["search_result"]
    assert all(c["title"] != "wages.md" for c in seen["mixed"].get("citations", [])), seen["mixed"]
    refused = seen["foreign"]["refused"]
    assert "none of the documents this draft reads" in refused and "ingest_document" in refused, refused
    assert "Nothing was run or spent" in refused
    assert len(seen["trials"]) == 1 and seen["embedded_after_refusal"] == 0, "the refusal started nothing"
    assert seen["ops"] == ["failed"], "recorded as the call's no-effect result"
    # at integration: the passed trial and the refused one each leave a receipt in this workspace only; the refusal's is
    # failed with its fixed reason code, names the draft it refused by hash, and its id is in the refusal's result
    passed, refused_receipt = seen["receipts"]
    assert passed["outcome"] == "passed" and passed["id"] == seen["mixed"]["receipt"]["id"], passed
    assert refused_receipt["kind"] == "draft_trial" and refused_receipt["outcome"] == "failed", refused_receipt
    assert refused_receipt["reason"] == "no_documents" and refused_receipt["facts"] == {}, refused_receipt
    assert refused_receipt["content_hash"].startswith("sha256:") and refused_receipt["content_hash"] != passed["content_hash"]
    assert seen["foreign"]["receipt"]["id"] == refused_receipt["id"], seen["foreign"]
    assert seen["other_receipts"] == [], "another workspace's record is untouched"


def test_a_person_who_is_not_client_staff_is_refused_before_any_document_is_pinned_or_embedded(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """Attack: a customer who signed up (not client staff) designs a knowledge agent: try_draft is not offered, and a call forged
    anyway is denied by dispatch and recorded, with no trial run, no world and no embedding request."""
    _staff(brain_client, "alice")      # bob is not staff
    _offer_at_p12(brain_client, monkeypatch)
    seen = {}

    async def scenario():
        from agentogami.capabilities.quality.tables import worlds
        script = [ToolCall("try_draft", {"question": QUESTION}), Text("Refused for bob.")]
        async with _api(brain_api_db, brain_client, tmp_path, script) as (api, kernel, products, wire, s):
            bob = person(s.client_id, "bob")
            wid = products.create(bob)
            await _document(kernel, wid, "menu", "menu.md", MENU)
            _knowledge_draft(products, wid, ["menu"])
            bob_run = await _say(api, kernel, wid, "Try it.", "b-1", name="bob")
            seen["bob_tools"] = {tool["name"] for tool in json.loads(wire.model.requests[0].body).get("tools", [])}
            seen["bob"] = _results(wire.model)[-1]
            seen["bob_denied"] = await _denied(kernel, bob_run)
            from agentogami.hosts.trial_receipts import read_receipts
            seen["receipts"] = read_receipts(products.owned(bob, wid), wid)
            seen["trials"] = await _trial_runs(kernel, wid)
            seen["embeddings"] = list(wire.embeddings)
            async with kernel.host.engine.connect() as conn:
                seen["worlds"] = (await conn.execute(select(worlds.c.world_id).where(worlds.c.workspace_id == wid))).all()
    run_async(scenario())

    assert "try_draft" not in seen["bob_tools"]
    assert "This tool is not available in this run." in seen["bob"] and "staff" not in seen["bob"], seen["bob"]
    assert [event["tool"] for event in seen["bob_denied"]] == ["try_draft"], seen["bob_denied"]
    assert seen["trials"] == [] and seen["worlds"] == [] and seen["embeddings"] == []
    # a refusal before the draft is read tried nothing, so it leaves no receipt
    assert seen["receipts"] == ([], 0), seen
