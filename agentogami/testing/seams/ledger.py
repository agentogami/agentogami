"""The dispatch ledger the kernel hook shares with the guards (work item 01.11; spec 02
dispatch-policy §4; design §7.3 step 6; spec 01 App. A G10).

- A dispatch token is opaque, single use and bound to its call: the key `(run_id, tool_call_id)`
  and the call's signature, its tool and the digest of its arguments (spec 02 dispatch-policy §4:
  "bound to `(run_id, tool_call_id, digest)`"; design §5 and §7.4 put the tool in the digest).
- A guard's refusal is kept for its run: a capability can catch the guard's exception and answer
  instead (G10), so the dispatch probe's `after_*` hooks and the model guard read the run's
  refusal here and raise it again. Per run, not per call: a refusal turned into a retry prompt
  skips the call's `after_tool_execute` (`tool_manager.py:340–351`), and a refused run must not go
  on to another step.
- The response the run's model returned is kept for its run (01.12; G11): the innermost model
  guard keeps what its handler, the SDK's call to the run's model, returned, and the outermost
  dispatch probe's `after_model_request` takes it to compare. A capability inside the dispatch
  probe, an inner `wrap_model_request`, can rewrite or replace the response before the dispatch
  probe's own `wrap_model_request` sees it; it cannot reach inside the model guard.
- What a probe keeps to compare, it keeps with its JSON then (`Kept`; 01.12 review, finding 1): the
  same object, changed in place, is not the one returned. The JSON is the one a durable record
  holds: `ModelMessagesTypeAdapter` for a response; for a tool's result, `pydantic_core.to_json`
  as the SDK sends it to the model. A value with no JSON form cannot be kept: the probe refuses it.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from pydantic_ai import ModelMessagesTypeAdapter, RunContext
from pydantic_ai.messages import ModelResponse
from pydantic_core import to_json

from agentogami.contracts import GuardViolation

CallKey = tuple[str | None, str | None]
"""A tool call within a run: the SDK's `run_id` and the call's `tool_call_id`."""


def call_key(ctx: RunContext[Any]) -> CallKey:
    return (ctx.run_id, ctx.tool_call_id)


# Pattern from hermes-agent@0a374d167 hermes_cli/middleware.py:apply_tool_request_middleware
# (L102–130): keep a copy of the payload as it came, and compare the payload with it afterwards
# (`!=`). Adapted: the copy is the JSON (`_safe_copy`, L50–59, falls back to a shallow copy when a
# deep copy fails, and a shallow copy misses a change in place: here, no JSON form refuses).
@dataclass(frozen=True)
class Kept:
    """A value a probe kept to compare later, and its JSON when kept."""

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


# Ported from hermes-agent@0a374d167 agent/tool_guardrails.py:ToolCallSignature (L166; from_call
# L173), _canonical_json (L207), canonical_tool_args (L211), _sha256 (L657); `to_metadata` left out.
@dataclass(frozen=True)
class ToolCallSignature:
    """Stable, non-reversible identity for a tool name plus canonical args."""

    tool_name: str
    args_hash: str

    @classmethod
    def from_call(cls, tool_name: str, args: Mapping[str, Any] | None) -> ToolCallSignature:
        return cls(tool_name=tool_name, args_hash=_sha256(canonical_tool_args(args or {})))


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def canonical_tool_args(args: Mapping[str, Any]) -> str:
    """Return sorted compact JSON for parsed tool arguments."""
    if not isinstance(args, Mapping):
        raise TypeError(f"tool args must be a mapping, got {type(args).__name__}")
    return _canonical_json(args)


def _sha256(value: str) -> str:
    # surrogatepass: web-scraped results can carry unpaired UTF-16 surrogates; a
    # strict encode would raise and take down the conversation loop.
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


def check_signature(key: CallKey, bound: ToolCallSignature, signature: ToolCallSignature) -> None:
    """Raises `GuardViolation` unless `signature` is the one the call's token was minted for
    (`bound`): the same tool and the same arguments."""
    if signature.tool_name != bound.tool_name:
        raise GuardViolation(
            f"the dispatch token for run {key[0]}, call {key[1]} was minted for {bound.tool_name},"
            f" not {signature.tool_name}"
        )
    if signature.args_hash != bound.args_hash:
        raise GuardViolation(f"the dispatch token for run {key[0]}, call {key[1]} is bound to other arguments")


class DispatchLedger:
    """The live dispatch tokens, shared by the hook that mints them and the guards that redeem them.

    Redeeming takes the token, whether or not the signature matches: a mismatch spends it, so a
    changed call cannot retry its way through.

    `model_guarded` turns true when a model guard is made on this ledger: from then on the dispatch
    probe accepts only a response the run's model returned to that guard, unchanged (G11).
    """

    def __init__(self) -> None:
        self._live: dict[CallKey, tuple[str, ToolCallSignature]] = {}
        self._refused: dict[str | None, Exception] = {}
        self._responses: dict[str | None, Kept] = {}
        self.model_guarded = False

    def mint(self, key: CallKey, signature: ToolCallSignature) -> str:
        token = secrets.token_hex(16)
        self._live[key] = (token, signature)
        return token

    def redeem(self, key: CallKey, signature: ToolCallSignature) -> str:
        """The call's token, now used up. Raises `GuardViolation` when the call has none, or when
        the token was minted for another tool or other arguments."""
        live = self._live.pop(key, None)
        if live is None:
            raise GuardViolation(f"no dispatch token for run {key[0]}, call {key[1]}")
        token, bound = live
        check_signature(key, bound, signature)
        return token

    def revoke(self, key: CallKey, token: str) -> None:
        """Ends `token` if it is still live; another token for the same key stays."""
        if self._live.get(key, (None, None))[0] == token:
            del self._live[key]

    def refuse(self, run_id: str | None, refusal: Exception) -> None:
        """Keeps a guard's refusal for its run; the first one stands."""
        self._refused.setdefault(run_id, refusal)

    def check(self, run_id: str | None) -> None:
        """Raises the run's refusal again, if it had one."""
        refusal = self._refused.get(run_id)
        if refusal is not None:
            raise refusal

    def keep_response(self, run_id: str | None, response: Kept) -> None:
        """Keeps the response the run's model just returned to the model guard, with its JSON."""
        self._responses[run_id] = response

    def take_response(self, run_id: str | None) -> Kept | None:
        """The response the run's model returned since the last take, now taken; None if none."""
        return self._responses.pop(run_id, None)
