"""04.88 / D148,D153: need/card plus fixed trusted probe and metadata actions.

Hermes database_server.py separates fixed metadata from query execution. Reuse
our approved sealed services; no arbitrary SQL, resolver, actor or secret input.
"""
import asyncio
import json
from functools import partial

from agentogami.api import EffectClass, NEVER, ToolSpec, ToolOutcome, tool
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints

from brain import tool_text
from brain.connection_destination import CatalogNeed, ConnectionNeed, RefArgs, _BoundConnections
from brain.proposal import NativeToolLostResponseFixture, PROPOSAL_REPLAY_WINDOW_S, _lost_response_setup as _note_lost_response_setup
from brain.tool_text import describe
from brain.ext.workspace import WorkspaceError


# P66: what `probe_unsupported` means, for the designer and the client. The platform tests a database, the key pair of the
# deployment's shop connector (one probe reads both values) and the key of a connector propose_connector made (W7a: its own
# probe read). An ssh key is tested through the database that uses it, and any other key has no test.
PROBE_UNSUPPORTED_HINT = ("No connector names this key with a test, so the platform cannot test it and the source keeps "
    "waiting. For a web API, propose_connector makes the connector whose refs and probe read test the key; open the card "
    "with exactly the ref it names. Otherwise do not ask the client to test it again: if they do not need it, they press "
    "Skip next to the source on the \"Sources you named\" card in Talk. A WooCommerce shop uses its own connector (propose_agent_ops "
    "add_capability woocommerce) instead.")
# The key's connector has no read without a value, so test_connection sent nothing by itself (`sent: false`)
READ_CHECKS_HINT = ("The key is saved but not checked, because this API has no read without a value: go on with the design, and your first "
    "try_connector_read with an example value (from the API's description or the client) checks it; do not call the key wrong.")
READ_CHECKED_HINT = "Nothing was sent now: this is what your last try_connector_read found, and the next one checks the key again."
SSH_HINT = ("An ssh key has no test of its own: it is tested through the database that reaches its host. Test that database's "
            "card, not this one.")


# A model never moves a stored login. A card naming another address than the one the
# client stored for the ref would ask them to hand the login to an address the model chose (from a planted document, say).
STORED_ELSEWHERE = ("The client stored this login for another database address, and you never move a stored login. Open the card "
                    "with no destination: it shows the stored address, and the client changes it on the card if it is wrong.")


async def _moves_a_stored_login(bound, args):
    """Whether this need names a destination other than the one the person stored for its ref (a database's, with any ssh route
    in it: the only destination a need names). A need with no destination, or one for a ref with nothing stored, moves nothing.
    Reads the person's own credential metadata (never a value)."""
    destination = args.get("destination")
    if destination is None or bound.credentials is None:
        return False
    need = CatalogNeed.model_validate(args).model_dump(exclude_none=True, by_alias=True)
    # the host's read answers None where it has no credential authority (no keys configured, no scope): nothing is stored there
    stored = await bound.credentials.stored_destination(bound.principal, need["ref"])
    return stored is not None and stored != need["destination"]


def _bound(ctx):
    from brain.bound_services import _BoundBrain
    bound = ctx.deps.connections if isinstance(ctx.deps, _BoundBrain) else ctx.deps
    if not isinstance(bound, _BoundConnections):
        raise WorkspaceError("connections require the authenticated host binding")
    return bound


def _action(action, ctx):
    bound = _bound(ctx)
    if (action.prepared.call_key[0], action.generation) != (bound.run_id, bound.generation):
        raise WorkspaceError("connection run binding changed")
    return bound


def _resource(args, ctx):
    bound = _bound(ctx)
    if bound.check is not None:
        bound.check()
    return bound.destination.resource()


# A ready connection (`catalog`, from find_connection) is offered at p13 and p13l; the other prompts keep their schema byte for byte.
@tool(ToolSpec(name="record_connection_need", version="1",
    input_model=CatalogNeed if tool_text.PROMPT in ("p13", "p13l") else ConnectionNeed,
    scopes=("workspace.notes",), effect=EffectClass.WRITE_IDEMPOTENT, approval=NEVER,
    resolve_resource=_resource,
    resolve_preconditions=lambda args, ctx: _bound(ctx).destination.preconditions(),
    idempotency_window_s=PROPOSAL_REPLAY_WINDOW_S))
async def record_connection_need(action, ctx):
    """Draft a connection need and write-only card. This never approves or verifies it."""
    bound = _action(action, ctx)
    moved = await _moves_a_stored_login(bound, action.prepared.model_dump(mode="json")["args"])
    if moved:
        return ToolOutcome.no_effect_failure(model_result=json.dumps(
            {"ok": False, "error": "stored_elsewhere", "message": STORED_ELSEWHERE}))
    if bound.check is None:
        return await asyncio.to_thread(bound.destination.execute, action, principal=bound.principal)
    return await asyncio.to_thread(bound.destination.execute, action, check=partial(bound.check, action), principal=bound.principal)


def _lost_response_setup():
    return _note_lost_response_setup(note="record_connection_need")


record_connection_need = record_connection_need.model_copy(update={"fixtures": (
    NativeToolLostResponseFixture(record_connection_need.spec, record_connection_need.fn, _lost_response_setup),)})


@tool(ToolSpec(name="test_connection", version="1", input_model=RefArgs,
    scopes=("credentials.write",), effect=EffectClass.READ, approval=NEVER))
async def test_connection(action, ctx):
    """Test the actual owner's stored ref using fixed trusted code; never supply a value."""
    bound = _action(action, ctx)
    if bound.credentials is None:
        raise WorkspaceError("credential card is unavailable on this host")
    ref = action.prepared.args["ref"]
    if bound.trials is not None:
        # RF-18 review finding 2: after a try read client data in this run, a key test that would send a request the brain
        # drafted (a connector's probe, an MCP server's listing) is refused; the host decides (hosts/brain_trials.probe_refusal)
        refused = await bound.trials.probe_refusal(ref)
        if refused is not None:
            return ToolOutcome.no_effect_failure(model_result={"error": "client_data_read", "message": refused})
    shop = getattr(bound.destination, "shop", None)
    result = await bound.credentials.probe(bound.principal, ref)
    answer = {**result, "untrusted": True}
    if shop is not None and ref == shop[1]:
        # The shop's secret has no test of its own: the platform tested the pair through its key, and this is that test.
        # Never the skip hint: the secret is used, and it resolves with its key.
        answer["note"] = f"{ref} is tested together with its key {shop[0]}: this result is the pair's test."
    elif result.get("sent") is False:
        answer["hint"] = READ_CHECKS_HINT if result.get("error") == "key_not_checked" else READ_CHECKED_HINT
    elif result.get("error") == "probe_unsupported":
        # P66: the platform has no test for this key, so the source can only be skipped by the client (Hermes file_tools.py
        # L104: a result carries a `hint`). The same words are in the tool's description, where they are not untrusted data.
        cards = await bound.credentials.current_tests(bound.principal, [ref])
        answer["hint"] = SSH_HINT if cards and cards[0]["kind"] == "ssh" else PROBE_UNSUPPORTED_HINT
    return ToolOutcome.success(model_result=answer)


@tool(ToolSpec(name="introspect_database", version="1", input_model=RefArgs,
    scopes=("credentials.write",), effect=EffectClass.READ, approval=NEVER))
async def introspect_database(action, ctx):
    """Read fixed untrusted schema/keys/counts only. Row reads require task approval."""
    bound = _action(action, ctx)
    if bound.introspection is None:
        raise WorkspaceError("credential metadata is unavailable on this host")
    result = await bound.introspection.introspect(bound.principal, action.prepared.args["ref"])
    answer = {"ok": result.ok, "error": result.error, "metadata": result.metadata, "untrusted": True}
    if getattr(result, "message", None):
        answer["message"] = result.message   # The plain sentence of the connection stage that failed
    return ToolOutcome.success(model_result=answer)


class FindConnectionArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    query: Annotated[str, StringConstraints(max_length=200)]


NOT_LISTED = ("Not one of the ready connections, which is no limit: connect it as usual, by its API, its database or an MCP server "
              "(the client's own or a public one).")


@tool(ToolSpec(name="find_connection", version="1", input_model=FindConnectionArgs, scopes=("tools.read",),
    effect=EffectClass.READ, approval=NEVER))
async def find_connection(action, ctx):
    """Look up the systems the platform already knows (the ready connections) by the name the client used ("Calendly", "my
    booking page"): what each gives, how the client connects it (sign in, or paste a key, with the steps) and which tools
    read or change data. When the system is there, open its card with record_connection_need catalog <slug>: the platform
    fills the address and sign-in. When it is not, connect it as usual: this list is no limit. Not needed for an MCP server the
    client names by its address. Reads only."""
    catalog = getattr(_bound(ctx).destination, "catalog", None)
    query = action.prepared.model_dump(mode="json")["args"]["query"]
    if catalog is None:
        return ToolOutcome.success(model_result={"count": 0, "found": [], "note": "no ready connections on this host"})
    found = await asyncio.to_thread(catalog.find, query)
    if not found.get("found"):   # an empty answer alone was read as "it cannot be connected"
        found = {**found, "note": NOT_LISTED}
    return ToolOutcome.success(model_result=found)


from brain.tool_text import describe  # noqa: E402  (Lane P: p11 rules live in the description)
# The turn guards (ext/brain/guards.py) wrap the body of each declared brain tool.
from brain.guards import guarded  # noqa: E402
record_connection_need = describe(guarded(record_connection_need))
test_connection = describe(guarded(test_connection, finishes=True))   # a build waits for it (guards.py G2)
introspect_database = describe(guarded(introspect_database))
find_connection = guarded(find_connection)   # its docstring is its whole text; held from p13 on (brain/kernel.py)
