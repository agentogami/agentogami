"""May this account add people to its team? One optional rule, consulted by the team routes; yes by default.

The engine has no opinion on who may have a team: an account may invite unless a rule says otherwise. A host that sells teams
(an installed billing plugin, for example) registers ONE rule on the kernel with `set_team_join_rule`; the team routes ask it
through `may_add_members` before an invitation is made and when the owner's view says whether they can invite. The rule answers
`None` (allowed) or a `JoinRefused`: its own status, code and fixed sentence, which the route sends as they are. A host without a
rule (a self-hosted install, a host with billing off) allows every account.

The rule is trusted host code, called with the account id (the owner's tenant). It never sees an address or a request.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

__all__ = ["JoinRefused", "TeamJoinRule", "may_add_members", "set_team_join_rule"]


@dataclass(frozen=True)
class JoinRefused:
    """A rule's refusal: the HTTP status, a stable code and a fixed sentence (never built from a caller's value)."""

    code: str
    message: str
    status: int = 402


TeamJoinRule = Callable[[str], Awaitable["JoinRefused | None"]]
"""`async (account) -> JoinRefused | None`: `None` lets the account add people."""


def set_team_join_rule(kernel: Any, rule: TeamJoinRule | None) -> None:
    """Register `rule` as the one team-join rule of `kernel` (`None` removes it). A later call replaces an earlier one."""
    object.__setattr__(kernel, "_team_join_rule", rule)


async def may_add_members(kernel: Any, account: str) -> JoinRefused | None:
    """`None` when `account` may add people (no rule registered, or the rule allows it), else the rule's refusal."""
    rule = getattr(kernel, "_team_join_rule", None)
    return None if rule is None else await rule(account)
