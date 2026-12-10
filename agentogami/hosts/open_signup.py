"""Open sign-up (B9; spec docs/refactor/specs/billing-credits-affiliates.md): with `AGENTOGAMI_GOOGLE_OPEN_SIGNUP=1`, a Google
account whose email Google VERIFIED (`google_signin.check_claims` already refuses the rest, before this runs) and that is not on the
list gets what an invited person gets: the invite path's account (`u-` and 16 hex of the email's sha256,
`identity_registry.invite_account`) and `identity.google.invite_grant`, recorded as a `google_invites` row by
`kernel/policy/google_invites.py` (its one writer) with `invited_by = "open-signup"`, never as an admin. The row and the registry's
list change together (the registry after the commit, as `hosts/admin_people.py` does), so the person is known to the API and to the
kernel's authority at once, and the operator can remove them from the People page like anyone: a removal keeps the row with a `removed_at` mark, so signing
in again is refused (`not_invited`) until an admin adds the person back, which clears the mark.

A refusal while it is on says why, as its own `?signin_error=` code (owner, 2026-11-04: a newcomer refused "not on the invite list"
under open sign-up is told the wrong thing): `signup_removed` (an admin removed this person), `signup_address` (the address cannot
be a row: not one plain ASCII address, or too long) and `signup_closed` (this deployment gives no grant, or the account cannot be
made). `GoogleSignIn.finish` passes them on unchanged; `not_invited` stays the answer only when open sign-up is off.

Unset (anything but "1") nothing here is installed and `GoogleSignIn.finish` refuses an unknown address with `not_invited`, as
before. A deployment without `identity.google.invite_grant` has no grant to give: it refuses too. The new person starts with no
paid plan (a billing provider, if any, makes their account lazily) and under the trial day cap; nothing here touches money.
"""
from __future__ import annotations

import logging
import os
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from agentogami.contracts import Scope
from agentogami.hosts.google_signin import SignInRefused
from agentogami.hosts.identity_registry import IdentityRegistry, RegistryRefused, invite_account
from agentogami.kernel.compose.deploy import plain_email
from agentogami.kernel.policy.google_invites import Invite, add_invite, is_removed, live_invite

__all__ = ["INVITED_BY", "OPEN_SIGNUP_VAR", "open_signup_for", "open_signup_wanted"]

logger = logging.getLogger(__name__)

OPEN_SIGNUP_VAR = "AGENTOGAMI_GOOGLE_OPEN_SIGNUP"
INVITED_BY = "open-signup"
MAX_EMAIL_CHARS = 254   # the longest address SMTP allows (RFC 5321 section 4.5.3.1.3): the People page's own bound (hosts/admin_people.py)


def open_signup_wanted(environ: Mapping[str, str] | None = None) -> bool:
    return (os.environ if environ is None else environ).get(OPEN_SIGNUP_VAR, "").strip() == "1"


def open_signup_for(kernel: Any, registry: IdentityRegistry) -> Callable[[Any], Awaitable[bool]]:
    """The sign-in's `open_signup(user) -> bool`: make the person (once) and return True, or raise `SignInRefused` with the reason."""

    async def admit(user: Any) -> bool:
        try:
            email = plain_email(user.email)
        except ValueError:
            raise SignInRefused("signup_address") from None   # not ASCII or not one address: it cannot be a row, and so cannot sign up
        if len(email) > MAX_EMAIL_CHARS:
            raise SignInRefused("signup_address")
        async with registry.writes:   # the registry's one write lock (the People page's and the team routes' too)
            if registry.member(email) is not None:
                return True
            now, client_id = kernel.clock(), kernel.host.settings.client_id
            invite = Invite(email, invite_account(email), False, INVITED_BY, now)
            try:
                registry.check_add(invite)
                async with kernel.host.units(Scope.system(client_id)) as uow:
                    if await is_removed(uow, client_id=client_id, email=email):
                        raise SignInRefused("signup_removed")   # the operator removed this person: they stay out until an admin adds them again (review round 1)
                    row = await add_invite(uow, client_id=client_id, email=email, account=invite.account, admin=False,
                                           invited_by=INVITED_BY, invited_at=now, revive=False)
                    if row is None:   # a row is there already: the panel invited this address a moment ago, or removed it since
                        row = await live_invite(uow, client_id=client_id, email=email)
                        if row is None:
                            raise SignInRefused("signup_removed")   # (review round 2) removed in that moment: refused, and the registry never learns of them
                registry.add(row)   # after the commit
            except RegistryRefused as refused:
                if refused.code == "exists" and registry.member(email) is not None:
                    return True
                raise SignInRefused("signup_closed") from None   # `invites_off` (no invite_grant), or an account that cannot be made
        logger.info("open sign-up: a new person signed up, account=%s", invite.account)   # the account, never the address
        return True

    return admit
