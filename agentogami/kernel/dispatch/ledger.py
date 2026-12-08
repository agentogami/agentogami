"""Dispatch tokens, the run's refusals and the response the run's model returned, shared by the
kernel tool capability, its guards and the model guard (work items 02.70, 02.71; spec 02
dispatch-policy §4, "Dispatch token", §5 rows 02.70–02.71; design §7.3 step 6, I2, I3; spec 01 App.
A.2 G10, G11).

- A dispatch token is opaque, single use and bound to its call: the key `(run_id, tool_call_id)`
  and the prepared action's digest (`TokenBinding`). A guard recomputes the digest from the call it
  is handed, its tool and its arguments, with the binding's other inputs and the one digest
  function (`prepare.action_digest`): a call with another tool or other arguments is refused. The
  token is random (`secrets.token_urlsafe`), never derived from the arguments.
- A guard's refusal is kept for its run: a capability inside the kernel one can catch the guard's
  exception and answer instead (G10), so the capability's `after_*` hooks read the run's refusal
  here and raise it again. Per run, not per call: a refusal turned into a retry prompt skips the
  call's `after_tool_execute` (`tool_manager.py:340–351`). Only its class and message are kept, and
  each check raises a fresh exception: a kept exception would hold its traceback's frames.
- The response the run's model returned is kept for its run (G11): the innermost model guard
  (02.50) keeps what its handler, the SDK's call to the run's model, returned, and the kernel
  capability's `after_model_request` takes it to compare. A capability inside the kernel one, an
  inner `wrap_model_request`, can rewrite or replace the response before the kernel's own
  `wrap_model_request` sees it; it cannot reach inside the model guard.
- A result or response is kept with its JSON then (`Kept`), so the same object changed in place is
  not the one returned (G11). The JSON is the one a durable record holds: `ModelMessagesTypeAdapter`
  for a response; for a tool's result, `pydantic_core.to_json` as the SDK sends it to the model. A
  value with no JSON form cannot be kept: refused.
"""

from __future__ import annotations

import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from pydantic import BaseModel
from pydantic_ai import ModelMessagesTypeAdapter, RunContext
from pydantic_ai.messages import ModelResponse
from pydantic_core import to_json

from agentogami.contracts import GuardViolation, PreparedAction, Principal
from agentogami.kernel.dispatch.prepare import _DeclaredArguments, _same_arguments, _snapshot_arguments, action_digest, canonical_args

CallKey = tuple[str | None, str | None]
"""A tool call within a run: the SDK's `run_id` and the call's `tool_call_id`."""



def call_key(ctx: RunContext[Any]) -> CallKey:
    return (ctx.run_id, ctx.tool_call_id)



# hermes-agent@0a374d167 hermes_cli/middleware.py:apply_tool_request_middleware (L102–130).
@dataclass(frozen=True)
class Kept:
    """A value kept to compare later, and its JSON when kept."""

    value: Any
    json: bytes

    def holds(self, value: Any, json: bytes | None) -> bool:
        """Whether `value` is the kept object and `json`, its JSON now, is unchanged (None, no
        JSON form any more, is a change)."""
        return value is self.value and json == self.json



def response_json(response: ModelResponse, ctx: RunContext[Any]) -> bytes | None:
    """The response as a durable record holds it (`ModelMessagesTypeAdapter`), or None when it has
    no JSON form. The run's IDs are filled in where unset, as the SDK fills them before
    `after_model_request` and before it stores a response (`_agent_graph.py:_finish_handling`,
    `_append_response`; `_utils.py:fill_run_metadata`), so that filling is no change."""
    filled = replace(
        response,
        run_id=response.run_id or ctx.run_id,
        conversation_id=response.conversation_id or ctx.conversation_id,
    )
    try:
        return ModelMessagesTypeAdapter.dump_json([filled])
    except Exception:  # no JSON form (`PydanticSerializationError`, a cycle): the caller refuses
        return None



def result_json(result: Any) -> bytes | None:
    """A tool's result as JSON, or None when it has no JSON form: `pydantic_core.to_json` with bytes
    as base64, the settings of the adapter the SDK sends a result to the model with
    (`messages.py:tool_return_ta`, L1083; `ToolReturnPart.model_response_str`)."""
    try:
        return to_json(result, bytes_mode="base64")
    except Exception:  # no JSON form: the caller refuses
        return None



# hermes-agent@0a374d167 agent/tool_guardrails.py:ToolCallSignature, L165), with changes: the bound
# digest is the prepared action's over `DIGEST_INPUTS`, not the sha256 of the tool and its args, so
# the check recomputes it with the binding's other inputs; the refusals keep their texts.
@dataclass(frozen=True)
class TokenBinding:
    """The prepared digest/principal, compiled declared meaning, and exact detached SDK kwargs.

    Stored JSON is reconstructed before replay; it cannot replace typed executable kwargs.
    Missing private schema or SDK-argument authority refuses even an otherwise matching digest.
    """

    prepared: PreparedAction
    principal: Principal
    input_model: type[BaseModel] | None = None
    sdk_args: Mapping[str, Any] | None = field(default=None, repr=False, compare=False)
    execution_bound_s: float | None = None  # trusted admitted bound, never model args (03.22)
    idempotency_key: str | None = None  # committed operation key, never a mutable caller ContextVar (04.15)
    _arguments: _DeclaredArguments | None = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_arguments", None if self.input_model is None else
                           _DeclaredArguments.for_model(self.input_model))
        object.__setattr__(self, "sdk_args", None if self.sdk_args is None else _snapshot_arguments(self.sdk_args))

    @property
    def digest(self) -> str:
        return self.prepared.digest

    def check(self, key: CallKey, tool_name: str, args: Mapping[str, Any] | None) -> None:
        """Raises `GuardViolation` unless a call to `tool_name` with `args` is the one the token was
        minted for: exact SDK values, faithful declared reconstruction, and the same digest."""
        if tool_name != self.prepared.tool:
            raise GuardViolation(
                f"the dispatch token for run {key[0]}, call {key[1]} was minted for {self.prepared.tool},"
                f" not {tool_name}"
            )
        bound = self.prepared.model_dump(mode="json")
        try:
            if self._arguments is None or self.sdk_args is None or not _same_arguments(self.sdk_args, args):
                raise ValueError("missing declared argument authority")
            canonical = canonical_args(args)
            self._arguments.validate(args, canonical)
            digest: str | None = action_digest(
                self.principal,
                tool=tool_name,
                version=bound["tool_version"],
                args=canonical,
                resource=bound["resource_key"],
                preconditions=bound["preconditions"],
            )
        except Exception:
            digest = None
        if digest != self.digest:
            raise GuardViolation(f"the dispatch token for run {key[0]}, call {key[1]} is bound to other arguments")



# its class and message only.
class TokenLedger:
    """The live dispatch tokens, each run's first refusal, and the response each run's model
    returned.

    Redeeming takes the token, whether or not the signature matches: a mismatch spends it, so a
    changed call cannot retry its way through. One event loop owns the ledger: no lock.

    `model_guarded` turns true when the model guard (02.50) is made on this ledger: from then on the
    kernel capability accepts only a response the run's model returned to that guard, unchanged
    (G11). Until then it compares with the one its own `wrap_model_request` returned.
    """

    def __init__(self) -> None:
        self._live: dict[CallKey, tuple[str, TokenBinding]] = {}
        self._refused: dict[str | None, tuple[type[Exception], str]] = {}
        self._responses: dict[str | None, Kept] = {}
        self.model_guarded = False

    def mint(self, key: CallKey, binding: TokenBinding) -> str:
        token = secrets.token_urlsafe(32)
        self._live[key] = (token, binding)
        return token

    def redeem(self, key: CallKey, tool_name: str, args: Mapping[str, Any] | None) -> tuple[str, TokenBinding]:
        """The call's token, now used up, and what it was bound to. Raises `GuardViolation` when the
        call has none, or when the token was minted for another tool or other arguments."""
        live = self._live.pop(key, None)
        if live is None:
            raise GuardViolation(f"no dispatch token for run {key[0]}, call {key[1]}")
        token, binding = live
        binding.check(key, tool_name, args)
        return token, binding

    def revoke(self, key: CallKey, token: str) -> None:
        """Ends `token` if it is still live; another token for the same key stays."""
        if self._live.get(key, (None, None))[0] == token:
            del self._live[key]

    def refuse(self, run_id: str | None, refusal: Exception) -> None:
        """Keeps a refusal for its run, as its class and message: never the exception, whose
        traceback holds the frames it passed. The first one stands."""
        self._refused.setdefault(run_id, (type(refusal), str(refusal)))

    def check(self, run_id: str | None) -> None:
        """Raises the run's refusal again, a fresh exception of its class each time, if it had one."""
        refused = self._refused.get(run_id)
        if refused is not None:
            kind, message = refused
            raise kind(message)

    def keep_response(self, run_id: str | None, response: Kept) -> None:
        """Keeps the response the run's model just returned to the model guard, with its JSON."""
        self._responses[run_id] = response

    def take_response(self, run_id: str | None) -> Kept | None:
        """The response the run's model returned since the last take, now taken; None if none."""
        return self._responses.pop(run_id, None)
