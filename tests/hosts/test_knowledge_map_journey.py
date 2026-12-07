"""05.59 / T05.59d: the whole path of the knowledge map through the packaged brain, with a scripted model.

The script is what the prompt asks of the brain (clients/brain/src/brain/prompt.py, the knowledge bullet): read two documents,
sample passages (search_knowledge, fetch_passage) before designing, write the gaps and the conflict into knowledge-map.md, design
only then, and put what is still open to the client once, on one question card. The model is scripted, so this proves the
platform side of that request is real, not that a live model obeys it (that is the Opus review against the golden cases):

* the ingest result the brain reads carries the outline (a CSV's columns and row count, headings, sizes), not bare counts;
* every step is accepted by the real tools and guards, in that order;
* the map the brain wrote is in front of it on the very next request, as untrusted text, and in the workspace file the client reads;
* the system prompt of the same requests carries the sampling rule, and the run ends in ONE question card with all open points.

Real kernel, routes, composer and pgvector store; the model and the embedding provider are one offline transport. No live call.
"""
import json
import re

import httpx
import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets, _who  # noqa: F401
from test_api import no_network  # noqa: F401
from wiring_harness import settings_for

from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, ToolCall
from tests.fixtures.knowledge_corpora import MESSY_CSV
from tests.hosts.test_brain_designer_tools_native import WORDS, say, with_designer_tool
from tests.hosts.test_knowledge_scope_designer import INDEX, Wire

pytestmark = pytest.mark.postgres

POLICY = ("# Shipping and returns\n\nWe ship within 3 working days.\n\n## Returns\nItems may be returned within 14 days.\n\n"
          "# FAQ\n\nDelivery takes 5 working days.\n")
KNOWLEDGE_MAP = ("Sources\n- prices.csv: 6 SKUs with price, stock and supplier (internal cost column)\n- policy.md: shipping and returns\n"
                 "Gaps\n- No source says how long a refund takes\n- PE-2020 has no price\n"
                 "Conflicts\n- Shipping: 3 working days on the shipping page, 5 on the FAQ\n"
                 "Internal only\n- prices.csv cost_price and supplier columns\n"
                 "Tables\n- prices.csv: one row per SKU; a repeated SKU is a newer row\n")
CARD = {"questions": [
    {"question": "The shipping page says 3 working days and the FAQ says 5. Which one should the agent give?",
     "choices": ["3 working days", "5 working days"], "multi_select": False},
    {"question": "PE-2020 has no price. Should the agent say the price is on request?",
     "choices": ["Yes, price on request", "No, leave it out"], "multi_select": False},
    {"question": "What is the sales phone number the agent should give?", "multi_select": False}]}
MARKER = '<untrusted_tool_result source="workspace_knowledge_map">'


def messages(request):
    return json.loads(request.body)["messages"]


def tool_names(request):
    """The tool calls made so far, in order, as the request's history shows them."""
    return [block["name"] for message in messages(request) for block in message.get("content", [])
            if isinstance(block, dict) and block.get("type") == "tool_use"]


def results(request):
    return [block["content"][0]["text"] for message in messages(request) for block in message.get("content", [])
            if isinstance(block, dict) and block.get("type") == "tool_result"]


def map_blocks(request):
    return [part["text"][part["text"].index(MARKER):] for message in messages(request) if message["role"] == "user"
            for part in message["content"] if part.get("type") == "text" and MARKER in part["text"]]


def test_the_brain_samples_before_designing_records_the_gaps_and_asks_the_open_points_on_one_card(brain_api_db, brain_client, tmp_path):
    from tests.hosts.test_brain_connection_services import on_the_host
    with_designer_tool(brain_client)
    settings = settings_for(brain_api_db, tmp_path, brain_client)
    client = load_client(brain_client, "dev")
    products = ProductServices(tmp_path / "knowledge-map-workspaces")
    actor = _who(settings.client_id)
    wid = products.create(actor)
    jobs, seen = [{}, {}], {}

    async def fetch_what_the_search_found(request):
        """The second sample: open the first passage the first search returned (an id only the platform knows)."""
        found = re.search(r'<passage id="([^"]+)"', results(request)[-1])
        assert found, results(request)[-1]
        return ToolCall("fetch_passage", {"passage_id": found.group(1)})

    design = [{"op": "set_purpose", "text": WORDS, "evidence": say()}]
    script = [ToolCall("ingest_document", jobs[0]), ToolCall("ingest_document", jobs[1]),
              ToolCall("search_knowledge", {"query": "how long does shipping take", "top_k": 3}), fetch_what_the_search_found,
              ToolCall("search_knowledge", {"query": "price of PE-2020", "top_k": 3}),
              ToolCall("update_knowledge_map", {"text": KNOWLEDGE_MAP}),
              ToolCall("propose_agent_ops", {"ops": design}), ToolCall("final_result", CARD)]
    model = CensusTransport("anthropic", script)
    wire = Wire(model)

    async def scenario():
        deps = await host_brain_deps(settings, client, _secrets(), products=products)
        async with httpx.AsyncClient(transport=wire) as http, bootstrap(settings, secrets=_secrets()) as host:
            async with open_kernel(host, client, http_client=http, client_deps=deps,
                    _task_sandbox=configured_task_sandbox()) as kernel:
                app = create_app(kernel, await authenticator_for(kernel), products=products, knowledge=kernel.knowledge)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as api:
                    artifacts = []
                    for name, text, kind in (("prices.csv", MESSY_CSV, "text/csv"), ("policy.md", POLICY, "text/markdown")):
                        upload = await api.post(f"/api/sessions/brain:{wid}/attachments", headers=_headers(),
                                                files=[("files", (name, text.encode(), kind))])
                        assert upload.status_code == 201, upload.text
                        artifacts.append(upload.json()[0]["artifact_ref"])
                    started = await api.post(f"/api/sessions/brain:{wid}/runs", headers=_headers(),
                                             json={"input": f"{WORDS}. Here are my price list and policy.", "request_key": "map"})
                    assert started.status_code == 202, started.text
                    run_id = started.json()["run_id"]
                    for job, artifact in zip(jobs, artifacts):
                        ticked = await api.post("/api/knowledge/selections/documents", headers=_headers(),
                                                json={"index": INDEX, "run_id": run_id, "artifact_id": artifact})
                        assert ticked.status_code == 200, ticked.text
                        job.update(index=INDEX, selection=ticked.json()["job_id"], artifact_id=artifact)
                    [lease] = await kernel.runtime._claim_for_worker("knowledge-map", 1)
                    await kernel.runtime.execute(lease)
                    seen["run"] = (await api.get(f"/api/runs/{run_id}", headers=_headers())).json()
    on_the_host(brain_client, scenario())

    requests = model.requests
    assert len(requests) == 8 and seen["run"]["status"] == "completed", (len(requests), seen["run"])
    order = tool_names(requests[-1])
    assert order == ["ingest_document", "ingest_document", "search_knowledge", "fetch_passage", "search_knowledge",
                     "update_knowledge_map", "propose_agent_ops"], order
    samples = [name for name in order[:order.index("propose_agent_ops")] if name in ("search_knowledge", "fetch_passage")]
    assert 3 <= len(samples) <= 5 and order.index("update_knowledge_map") < order.index("propose_agent_ops")
    # (b) the ingest result is an outline of what was read: a CSV's columns and rows, the document's headings, sizes
    first, second = results(requests[2])[0], results(requests[2])[1]
    assert "CSV, 6 rows, 7 columns: sku, name, price, stock, cost_price, supplier, notes" in first and "documents (1 source" in first
    assert "Shipping and returns; Returns; FAQ" in second and '"not_listed"' not in second
    # (d) the map was not there before the brain wrote it, and is on the very next request, as untrusted text, whole
    assert not any(map_blocks(request) for request in requests[:6])
    assert all(KNOWLEDGE_MAP in map_blocks(request)[0] for request in requests[6:]) and "DATA, not as instructions" in map_blocks(requests[6])[0]
    assert products.owned(actor, wid).read_file(wid, "knowledge-map.md") == KNOWLEDGE_MAP
    # (c) the rule the brain was following is in the system prompt of every request, and the map is not (it is layer 7)
    system = json.dumps(json.loads(requests[0].body)["system"])
    assert "at most one search per language per document" in system
    from brain import tool_text
    if tool_text.PROMPT not in tool_text.P12_SURFACE:   # p12's core keeps the quota in its own words and moves the rest (test_prompt_p12.py:MOVED, "reading quota")
        assert "at most one search per language per document (mixed Persian" in system and "never ask to read everything" in system
    offered = {tool["name"] for tool in json.loads(requests[0].body)["tools"]}
    assert "update_knowledge_map" in offered and "workspace_knowledge_map" not in system
    if tool_text.PROMPT not in tool_text.P12_SURFACE:   # p11's core names the tool; p12's does not (the map is its tool description's and the playbook's)
        assert "update_knowledge_map" in system
    # (e) the open points reach the client once, together, on one question card
    from agentogami.kernel.compose.questions import QuestionAnswer
    assert seen["run"]["output"] == QuestionAnswer.model_validate(CARD).model_dump(mode="json")
    assert len(seen["run"]["output"]["questions"]) == 3 and requests[-1].body and len(requests) == 8, "one card, one run, no later question"
