"""Host authority view for 03.04/03.10 (spec 03 sections 4.2-4.3).

CurrentAuthority fulfills the host AuthorityPort with trusted membership beside
the current principal. Membership must never be inferred from scopes or supplied
by an approval caller. The deployment source is immutable until host restart.
"""

from dataclasses import dataclass
from typing import Protocol

from agentogami.contracts import Principal, PrincipalKind


@dataclass(frozen=True)
class CurrentIdentity:
    principal: Principal
    roles: frozenset[str]
    # Trusted identity-provider metadata, never inferred from role names.
    client_staff: bool = False
    # Set only by the Studio host while the person who owns the agent's workspace tries that agent there
    # (hosts/builder_runs.py): alone in the try-out, they may answer the card of their own call. Nobody else ever has it.
    own_trial: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "roles", frozenset(self.roles))


class CurrentAuthority(Protocol):
    async def current(self, client_id: str, tenant_id: str, subject_id: str) -> CurrentIdentity | None: ...


def narrow_requester(principal: Principal, current: CurrentIdentity | None) -> CurrentIdentity | None:
    """P04-9/a stored trigger retains only its creator's current scopes.

    Callers obtain principal from the fenced/stored run, never model arguments.
    This is requester authority only: no reviewer roles or session grants follow.
    """
    if type(current) is not CurrentIdentity or type(current.principal) is not Principal:
        return None
    actual = current.principal
    if (actual.client_id, actual.tenant_id, actual.subject_id) != (
            principal.client_id, principal.tenant_id, principal.subject_id):
        return None
    if principal.kind is PrincipalKind.TRIGGER:
        if actual.kind is not PrincipalKind.USER:
            return None
        return CurrentIdentity(principal.model_copy(update={'scopes': principal.scopes & actual.scopes}), frozenset())
    return current if actual.kind is principal.kind else None


class PolicyRefusal(Exception):
    """An admission refusal with no authority to execute (03.06; driver-free)."""


# What the model is told when a person declines the card of a call. It says what the answer covers: the bare "deny" it replaces was
# read, with the denied turn kept in the conversation, as a ban on the action for good.
ONE_CALL = ("The answer was for this one call: do not make it again unchanged by yourself. If the person you are talking with asks "
            "for it again, now or in a later message, make the call again: a new approval card is shown, and it can be approved.")


def declined(own: bool) -> str:
    """The result of a call whose card a person declined, without a note. It names who did: `own`, the person the model is talking
    with (the run's own), else a reviewer. A result that named nobody was told to the person who had just pressed Deny as a refusal
    of the platform that gave no reason."""
    who = "The person you are talking with" if own else "A reviewer"
    return (f"{who} read the approval card of this call and pressed Deny. It did not run. This is that person's decision, not a "
            "refusal by the platform: say so in plain words, and ask what to change if you do not know. ") + ONE_CALL


DECLINED = declined(False)


class Blocked(PolicyRefusal):
    """Refused for the state of a resource or of the run, not by policy: the model is told, and it is never
    counted as a policy denial (design 7.3 "reported to the model as busy", 7.6; review H2-04)."""


# What the model is told when it repeats, in the same answer, a call whose card was declined: no second card is opened for it.
ALREADY_DECLINED = ("A person already pressed Deny on the approval card of this same call in this answer, so no new card was "
                    "shown and nothing ran. Say so in plain words and end your answer. If the person asks for it again in their next message, make "
                    "the call again: a new card is shown then.")

# What the model is told when an earlier write on the same resource has no known outcome: no approval is asked for the call (it
# could not run) and nothing is sent. The agent passes it on to its visitor, so it is written in everyday words.
PAUSED = ("This action is paused: an earlier one was sent and nobody could confirm whether it went through. Nothing was sent "
          "this time. It works again once the team has checked the earlier one. Tell the person so in plain words, and do not "
          "try it again in this answer.")
