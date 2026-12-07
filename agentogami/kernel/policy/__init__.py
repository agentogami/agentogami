"""policy (design §4.3 L315): who is acting and what they may do. 02.80 adds `evaluate`; 02.81 adds roles as a
ceiling (`scopes_for`) and the policy's content hash (`policy_hash`); 02.82 adds the root scope of a run
(`root_scope`: the agent's tools whose scopes the principal holds, I4) and the filter over it (`exposed`: what
context's layer 5 (02.96, a request-only filter) offers the model, which `evaluate` still checks at
execution).
02.83 adds tenancy (P-DP1): `principal_for` maps the account and user a token names to `tenant_id` and
`subject_id` (with `scopes_for` for the scopes), and `scope_of` is the `Scope` every repository query takes from a
principal, never the system scope (design §8.1 L797). 02.84 adds Chat mode: `root_scope(..., mode="chat",
capability_of=...)` drops every EXECUTE tool and the tools of the `tasks`, `execution` and `verification`
capabilities (`CHAT_DROPS`), and `route_mode` is how a router changes a run's mode: it narrows through
`RunScope.narrow` and cannot widen. `start(mode)` and approvals are spec 03's.

The code that reads and writes `policy_revisions` (`record_revision`, `revision_of`) is
`agentogami.kernel.policy.revisions`, and the port runtime calls at `start` (`RootScopeBinding`, which reads the
revision and returns `root_scope`'s result with it) is `agentogami.kernel.policy.root`. This package imports
neither: they use SQLAlchemy, and the client surface `agentogami.api` reaches this package through dispatch and
must load no database driver (`.importlinter`, `api-loads-no-driver-or-sdk`; `tests/test_api_surface.py`).
Keep this file free of it."""

from agentogami.kernel.policy.content import policy_hash
from agentogami.kernel.policy.evaluation import APPROVAL_NOT_ADMITTED, evaluate
from agentogami.kernel.policy.scopes import scopes_for
from agentogami.kernel.policy.scoping import CHAT_DROPS, exposed, root_scope, route_mode
from agentogami.kernel.policy.tenancy import principal_for, scope_of

__all__ = [
    "APPROVAL_NOT_ADMITTED",
    "CHAT_DROPS",
    "evaluate",
    "exposed",
    "policy_hash",
    "principal_for",
    "root_scope",
    "route_mode",
    "scope_of",
    "scopes_for",
]
