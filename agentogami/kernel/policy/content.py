"""The policy's content and its hash (work item 02.81; design §8.1 L785; spec 02 dispatch-policy §4 `policy_revisions`
row, state-events.md L57).

- `policy_content(spec)`: the canonical JSON form of an AgentSpec's `policy:` section: roles, approvals and
  `max_policy_denials` exactly as the spec gives them (a limit left out stays `None`: the profile's default is
  02.92's, so the content never has one filled in).
- `policy_hash(spec)`: the sha256 of that content's canonical JSON, 64 lowercase hex digits. One content, one
  hash, whatever the spelling: a role's scopes are a set, so their order and repeats do not matter.

Pure, and free of SQLAlchemy on purpose: the package `agentogami.kernel.policy` imports this module, and the
client surface `agentogami.api` reaches policy through dispatch, so policy's package must load no database driver
(`.importlinter`, `api-loads-no-driver-or-sdk`). The code that reads and writes `policy_revisions` is
`revisions.py`, which the package does not import.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from agentogami.contracts import PolicySpec

__all__ = ["policy_content", "policy_hash"]


def policy_content(spec: PolicySpec) -> dict[str, Any]:
    """The policy's content as plain JSON values: what `policy_revisions.content` stores and `policy_hash`
    digests. It is the spec's own dump, so a field `PolicySpec` gains is part of it with no edit here (a new
    field changes the hash: that is a new policy). Each role's scopes are sorted and made unique."""
    # Pattern from hermes-agent@0a374d167 gateway/hosted_room_execution_policy.py:RoomExecutionPolicy.from_mapping
    # (L53: `tuple(sorted(...))` on the toolsets before the digest, so the order of a set does not make a new
    # policy), with changes: sorted and unique scopes of each role; the rest is the spec's JSON dump.
    content = spec.model_dump(mode="json")
    content["roles"] = {role: sorted(set(scopes)) for role, scopes in content["roles"].items()}
    return content


# Pattern from hermes-agent@0a374d167 gateway/hosted_room_execution_policy.py:_policy_digest (L21-22: the sha256
# of the policy's compact JSON, `gateway/hosted_rooms_common.py:compact_json` L72-74, sorted keys and no
# spaces), with changes: UTF-8 without ASCII escaping, and NaN refused, the one rule of compose's `spec_hash`
# (`kernel/compose/load.py`) and dispatch's `canonical_json` (`kernel/dispatch/prepare.py`). Policy sits below
# both in the kernel layers (`.importlinter`), so it cannot import either; `tests/kernel/policy/
# test_revisions.py::test_policy_hash_uses_the_codebases_canonical_json` keeps the three the same.
def policy_hash(spec: PolicySpec) -> str:
    """The sha256 hex digest of `policy_content(spec)`. Policy computes it; a caller never supplies one."""
    canonical = json.dumps(
        policy_content(spec), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
