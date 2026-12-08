"""W: a web search is priced in the agent's own ledger like a model request. Through Composer, the real runtime and
Postgres, with fake sockets (no WaterCrawl call)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "capabilities"))
from test_web_tools import Secrets, completed_stream  # noqa: E402
from test_web_fetch import Network, resolver, response, web_module  # noqa: E402

from agentogami.capabilities.catalog import CATALOG
from agentogami.contracts import AgentSpec
from agentogami.kernel.compose import Composer
from agentogami.testing.census import ToolCensus
from execute_harness import Call, Rig, Turn, spec

pytestmark = pytest.mark.postgres

PRICE = 10_000  # USD 0.01 in micro-units, the price


def search_rig(runtime_db, monkeypatch, *, price, searches, results=None, sent=None, key=True):
    import agentogami.capabilities.web.descriptor as descriptor
    web = web_module()
    resolver(monkeypatch, [["93.184.216.34"]] * 8)
    monkeypatch.setenv("AGENTOGAMI_WEB_SEARCH_COST_MICRO", str(price))
    start = response(json.dumps({"uuid": "9b494ef0-a619-4df4-9782-98c8db4a46e5"}).encode(),
                     headers=b"Content-Type: application/json\r\n")
    network = Network(*[item for _ in range(searches if sent is None else sent) for item in (start, completed_stream(results=results))])
    secrets = Secrets(credential="synthetic-watercrawl-key")
    if not key:
        from agentogami.contracts import SecretErrorKind, SecretUnavailable
        resolve_key = secrets.resolve

        async def without_key(ref):
            if ref.secret == "WATERCRAWL_API_KEY":
                raise SecretUnavailable(ref.secret, SecretErrorKind.NOT_CONFIGURED)
            return await resolve_key(ref)
        secrets.resolve = without_key
    monkeypatch.setattr(descriptor, "descriptor", descriptor.WebDescriptor(
        client_factory=lambda **kwargs: web.create_web_client(network_backend=network, **kwargs)))
    original = Composer.__init__

    def configured(composer, **kwargs):
        original(composer, **kwargs)
        inherited = composer._secrets

        class Resolver:
            async def resolve(self, ref):
                return await (secrets.resolve(ref) if ref.secret.startswith("WATERCRAWL_") else inherited.resolve(ref))
        composer._secrets = Resolver()
        composer._catalog = CATALOG
        composer._client_root = Path(__file__).resolve().parents[3] / "examples" / "assist_minimal"
    monkeypatch.setattr(Composer, "__init__", configured)
    raw = spec(tools=()).model_dump(mode="json")
    raw["capabilities"] = {"web": {}}
    turns = [Turn(calls=(Call("web_search", {"query": f"offline query {n}"}),)) for n in range(searches)] + [Turn(text="done")]
    rig = Rig(runtime_db, turns, tools=(), scopes=frozenset(), agent=AgentSpec.model_validate(raw),
              allowed_tools=frozenset({"web_search"}), observer=ToolCensus())
    return rig, network, secrets


def tool_reservations(rig, run_id):
    return [row for row in rig.db.rows("reservations", "run_id = :r", {"r": run_id}) if row["purpose"] == "tool"]


def test_each_search_is_admitted_and_settled_in_the_agents_own_ledger(runtime_db, monkeypatch):
    rig, network, secrets = search_rig(runtime_db, monkeypatch, price=PRICE, searches=2)
    result = rig.execute(mode="chat")
    assert result.error is None
    held = tool_reservations(rig, result.lease.run_id)
    assert [(row["bound"], row["actual"], row["status"], row["currency"]) for row in held] == [(PRICE, PRICE, "settled", "USD")] * 2
    assert b"".join(network.writes).count(b"POST /api/v1/core/search/ HTTP/1.1") == 2
    # the key was used (it is on the wire to WaterCrawl) and is nowhere the model, a person or the ledger can read it
    assert b"synthetic-watercrawl-key" in b"".join(network.writes)
    seen = str(rig.events(result.lease.run_id)) + str(rig.census.bodies()) + str(rig.messages(result.lease.run_id))
    assert "synthetic-watercrawl-key" not in seen


def test_a_search_after_the_runs_allowance_is_spent_is_refused_and_stops_the_run(runtime_db, monkeypatch):
    """The rig's run allowance is USD 5, and the brake lets one admitted bound overshoot it (design 9.1): a first search priced
    above the allowance is admitted and settled, and the next one is refused before anything is sent or the key is read."""
    rig, network, secrets = search_rig(runtime_db, monkeypatch, price=6_000_000, searches=2)
    result = rig.execute(mode="chat")
    [only] = tool_reservations(rig, result.lease.run_id)
    assert (only["bound"], only["actual"], only["status"]) == (6_000_000, 6_000_000, "settled")
    assert b"".join(network.writes).count(b"POST /api/v1/core/search/ HTTP/1.1") == 1, "the refused search sent nothing"
    assert secrets.calls.count("WATERCRAWL_API_KEY") == 2, "the key was read only for the one search that went"
    assert "run.limit_reached" in [event["type"] for event in rig.events(result.lease.run_id)], "the run stops, not a quiet skip"


def test_without_a_price_a_search_writes_no_reservation(runtime_db, monkeypatch):
    """An export and a developer's machine: nothing is metered."""
    rig, network, secrets = search_rig(runtime_db, monkeypatch, price=1, searches=1)
    monkeypatch.delenv("AGENTOGAMI_WEB_SEARCH_COST_MICRO")
    result = rig.execute(mode="chat")
    assert result.error is None
    assert tool_reservations(rig, result.lease.run_id) == []


def test_a_search_that_sends_nothing_is_still_charged_until_dispatch_can_release_a_paid_read(runtime_db, monkeypatch):
    """PINS A KNOWN COST (REFERENCE-PARAMETERS "Web tools"). Dispatch settles a paid read at its price whenever the body
    ran (`capability.py:_execute`), and no path releases a hold when the tool refuses: a raised error is a failed read, also
    charged. So the search the run's cap refuses (the 11th) and a search with no key ("not set up") each cost the price though
    nothing was sent. The cap bounds it: a refused search still counts toward the run's tool calls and the no-progress guard."""
    rig, network, secrets = search_rig(runtime_db, monkeypatch, price=PRICE, searches=11, sent=10)
    result = rig.execute(mode="chat")
    assert result.error is None
    held = tool_reservations(rig, result.lease.run_id)
    assert [(row["actual"], row["status"]) for row in held] == [(PRICE, "settled")] * 11
    assert b"".join(network.writes).count(b"POST /api/v1/core/search/ HTTP/1.1") == 10, "the 11th sent nothing"
    assert "Search limit reached" in str(rig.census.bodies()[-1])


def test_a_search_with_no_key_is_charged_too_but_says_plainly_that_search_is_not_set_up(runtime_db, monkeypatch):
    rig, network, secrets = search_rig(runtime_db, monkeypatch, price=PRICE, searches=1, sent=0, key=False)
    result = rig.execute(mode="chat")
    [row] = tool_reservations(rig, result.lease.run_id)
    assert (row["actual"], row["status"]) == (PRICE, "settled")
    assert "Web search is not set up for this deployment" in str(rig.census.bodies()[-1])
    assert b"".join(network.writes) == b""
