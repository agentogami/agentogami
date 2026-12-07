"""Read-only scoped lookup and immutable replay binding (03.02/03.12; design 7.3/7.5).

Lookup does not authorize or write an operation. Pending approval uses03.03/06;
final results require current authorization, admitted/unknown belong to recovery.
"""

from __future__ import annotations

from typing import Protocol

from agentogami.contracts import GuardViolation, Operation, PreparedAction, Principal, Scope
from agentogami.kernel.dispatch.prepare import _DeclaredArguments, action_digest, canonical_args, canonical_json, op_id_for
from agentogami.kernel.policy import scope_of


class ReplayLookup(Protocol):
    """Internal read-only port; compose supplies the existing scoped state implementation.

    Dispatch's public import path loads neither SDK drivers nor state repositories, following
    the existing audit/spill ports. This port never admits or executes an operation.
    """

    async def lookup(self, scope: Scope, call_key: tuple[str, str]) -> Operation | None: ...


async def replay_check(
    call_key: tuple[str, str], *, principal: Principal, lookup: ReplayLookup,
) -> Operation | None:
    """The recorded call in authenticated tenancy, or None. Store failures propagate."""
    return await lookup.lookup(scope_of(principal), call_key)


def stored_action(operation, identity, spec, call_id, args) -> PreparedAction:
    """Reconstruct the recorded binding; never rerun resource/precondition callbacks.

    Pattern from hermes-agent@0a374d167 gateway/platforms/api_server_run_idempotency.py:
    RunIdempotencyStore.lookup (155-166), scoped lookup followed by fingerprint equality.
    Adapted to the durable operation digest and SDK's declared argument representation.
    """
    data = operation.model_dump(mode="json")
    if ((operation.run_id, operation.tool_call_id) != (identity.run_id, call_id)
            or (operation.tool, operation.tool_version, operation.effect) != (spec.name, spec.version, spec.effect)
            or operation.op_id != op_id_for((identity.run_id, call_id))
            or canonical_json(canonical_args(args)) != canonical_json(data["args"])
            or operation.digest != action_digest(identity.principal, tool=spec.name, version=spec.version,
                args=data["args"], resource=operation.resource_key, preconditions=data["preconditions"])):
        raise GuardViolation("replay differs from the recorded call binding")
    _DeclaredArguments.for_model(spec.input_model).validate(args, data["args"])
    return PreparedAction(call_key=(operation.run_id, operation.tool_call_id), **{
        name: data[name] for name in PreparedAction.model_fields if name != "call_key"})
